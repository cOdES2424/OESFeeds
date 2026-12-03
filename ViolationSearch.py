import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://apps.occ.ok.gov"
LOGIN_URL = f"{BASE_URL}/PSTPortal/Account/Login"
SEARCH_URL = f"{BASE_URL}/PSTPortal/PublicImaging/Home"
FEED_FILENAME = "violation_search_feed.xml"
STATUS_GUID = "occ-violation-search-no-results-status"
KEYWORDS = ("NOV", "NOCR", "SOR", "CONFIRMED RELEASE", "RELEASE REPORTING")

MAX_PAGES = 25
EMPTY_PAGE_RETRIES = 2
REQUEST_FAILURE_RETRIES = 3
MAX_CONSECUTIVE_EMPTY_PAGES = 3

def parse_search_date(value):
    """Accept MM/DD/YYYY or YYYY-MM-DD and return a date."""
    value = value.strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError(
        f"Invalid TEST_DATE {value!r}. Use MM/DD/YYYY or YYYY-MM-DD."
    )


def login(session):
    login_page = session.get(LOGIN_URL, timeout=(20, 90))
    login_page.raise_for_status()
    soup = BeautifulSoup(login_page.content, "html.parser")

    username = os.getenv("USERNAME")
    password = os.getenv("PASSWORD")
    if not username or not password:
        raise ValueError("USERNAME and PASSWORD environment variables are required.")

    login_data = {
        "UserName": username,
        "Password": password,
    }

    for hidden_input in soup.find_all("input", type="hidden"):
        name = hidden_input.get("name")
        if name:
            login_data[name] = hidden_input.get("value", "")

    print("Submitting OCC login", flush=True)
    response = session.post(LOGIN_URL, data=login_data, timeout=(20, 90))
    response.raise_for_status()

    response_soup = BeautifulSoup(response.content, "html.parser")
    password_field = response_soup.find("input", {"type": "password"})
    still_on_login_url = "/Account/Login" in response.url
    if still_on_login_url or password_field is not None:
        raise ValueError("OCC login failed")

    print("Logged in successfully", flush=True)
    return session


def build_search_url(search_date, page_number):
    formatted_date = search_date.strftime("%m/%d/%Y")
    encoded_date = urllib.parse.quote(formatted_date)
    return (
        f"{SEARCH_URL}?indexName=DateRange"
        f"&DateRangeFrom={encoded_date}&DateRangeTo={encoded_date}"
        f"&btnSubmitDateSearch=Search+by+Date+Range"
        f"&pageNumber={page_number}"
    )


def request_search_page(session, search_date, page_number, attempt):
    url = build_search_url(search_date, page_number)
    print(f"Navigating to page {page_number} (attempt {attempt})", flush=True)

    try:
        response = session.get(url, timeout=(20, 90))
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
        print(
            f"Page {page_number} request failed on attempt {attempt}: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
        return None

    response_soup = BeautifulSoup(response.content, "html.parser")
    login_form = response_soup.find(
        "form", action=lambda value: value and "/Account/Login" in value
    )
    if "/Account/Login" in response.url or login_form is not None:
        print("Session expired; logging in again...", flush=True)
        login(session)
        try:
            response = session.get(url, timeout=(20, 90))
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            print(
                f"Page {page_number} request failed after re-login: "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
            return None

    if response.status_code != 200:
        print(
            f"Page {page_number} returned HTTP {response.status_code}.",
            flush=True,
        )
        return None

    print(
        f"Navigated to page {page_number}; received "
        f"{len(response.content):,} bytes",
        flush=True,
    )
    return response


RESULTS_FOUND = "Results found"
NO_MATCHES = "No matches"
UNVERIFIED_EMPTY = "Unverified empty"
INCOMPLETE = "Incomplete search"
RETENTION = timedelta(hours=72)
MAX_ITEMS = 200
FEED_NS = "urn:oesfeeds:violation-search:1"
DISCOVERED = f"{{{FEED_NS}}}firstDiscovered"
OVERFLOW = f"{{{FEED_NS}}}overflowDiscovery"
OVERFLOW_KEY = "overflow:"
ET.register_namespace("oes", FEED_NS)
ROOT = Path(__file__).resolve().parent


def search_dates(test_date="", start="", end=""):
    if test_date and (start or end):
        raise ValueError("Use a single test date or a start and end date.")
    if test_date:
        return [parse_search_date(test_date)]
    if start or end:
        if not start or not end:
            raise ValueError("A date range requires both dates.")
        first, last = map(parse_search_date, (start, end))
        if first > last:
            raise ValueError("The start date must be on or before the end date.")
        return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    return [datetime.now(timezone.utc).date() - timedelta(days=15)]


def pagination_metadata(soup, page):
    """Use explicit page counters when present. Links alone do not prove an end."""
    pager = soup.select_one(".pagination, .pager, [aria-label='Pagination']")
    if not pager:
        return None
    counter = re.search(r"\bpage\s+(\d+)\s+of\s+(\d+)\b", pager.get_text(" ", strip=True), re.I)
    if counter:
        position, total = map(int, counter.groups())
        if position != page + 1 or position > total:
            raise ValueError("Portal page counter disagrees with the request.")
        return total
    active = pager.select_one(".active a[href], a[aria-current='page'][href]")
    if active:
        numbers = parse_qs(urlsplit(active["href"]).query).get("pageNumber")
        if numbers and numbers != [str(page)]:
            raise ValueError("Portal active page disagrees with the request.")
    return None


def parse_search_page(response, page):
    soup = BeautifulSoup(response.content, "html.parser")
    if soup.find("input", type="password"):
        raise ValueError("The portal returned a login form.")
    table = soup.find("table", id="tablePublicImagingSearchResults")
    if table is None or table.find("tbody") is None:
        raise ValueError("Missing results table or table body.")
    documents = []
    for row in table.tbody.find_all("tr", recursive=False):
        columns = row.find_all("td", recursive=False)
        if len(columns) == 1 and re.fullmatch(
            r"no (?:records|results|documents)(?: found| to display)?\.?",
            columns[0].get_text(" ", strip=True), re.I,
        ):
            continue
        if len(columns) < 6:
            raise ValueError("Unexpected document row structure.")
        image_id, facility, description, document_date = [
            columns[index].get_text(" ", strip=True) for index in (1, 2, 3, 5)
        ]
        if not image_id.isdecimal() or not description:
            raise ValueError("Invalid document ID or description.")
        # OCC can return documents by Creation Time. Image Date is used for RSS.
        parse_search_date(document_date)
        anchor = columns[0].find("a", href=True)
        if not anchor:
            raise ValueError("Document link missing.")
        documents.append({
            "id": image_id, "facility_id": facility, "description": description,
            "date": document_date, "link": urljoin(response.url, anchor["href"]),
        })
    return documents, pagination_metadata(soup, page)


def fetch_page(session, search_date, page):
    request_failures = blanks = attempt = 0
    while True:
        attempt += 1
        try:
            response = request_search_page(session, search_date, page, attempt)
            if response is None:
                raise ValueError("Document page request failed.")
            documents, total = parse_search_page(response, page)
        except (requests.RequestException, ValueError) as exc:
            request_failures += 1
            print(f"Page {page} failed validation or retrieval ({type(exc).__name__}).", flush=True)
            if request_failures > REQUEST_FAILURE_RETRIES:
                return None, None
            time.sleep(min(10 * request_failures, 30))
            continue
        if documents or blanks == EMPTY_PAGE_RETRIES:
            return documents, total
        blanks += 1
        time.sleep(4)


def scrape_all_pages(session, search_date):
    records = {}
    seen_pages = set()
    seen_ids = set()
    skipped = []
    gaps = []
    blank_pages = []
    issues = []
    total_pages = None
    terminated = False
    for page in range(MAX_PAGES):
        if page:
            time.sleep(2)
        documents, advertised_total = fetch_page(session, search_date, page)
        if advertised_total is not None:
            if total_pages is not None and total_pages != advertised_total:
                issues.append("Page count changed during the search.")
            total_pages = advertised_total
        if documents is None:
            skipped.append(page)
            blank_pages.clear()
        elif not documents:
            blank_pages.append(page)
            if total_pages is None and len(blank_pages) >= MAX_CONSECUTIVE_EMPTY_PAGES:
                terminated = True
                break
        else:
            gaps.extend(blank_pages)
            blank_pages.clear()
            signature = frozenset(entry["id"] for entry in documents)
            if signature in seen_pages:
                issues.append(f"Portal repeated a document page at index {page}.")
                break
            seen_pages.add(signature)
            seen_ids.update(signature)
            for entry in documents:
                if any(keyword in entry["description"].upper() for keyword in KEYWORDS):
                    records.setdefault(entry["id"], entry)
        if total_pages is not None and page + 1 >= total_pages:
            gaps.extend(blank_pages if seen_ids else [])
            terminated = True
            break

    if not terminated and not issues:
        issues.append("Page limit reached without evidence of the end.")
    if skipped:
        issues.append(f"Skipped page indices: {skipped}.")
    if gaps:
        issues.append(f"Blank pages within the result sequence: {gaps}.")
    if issues:
        outcome = INCOMPLETE
    elif not seen_ids:
        outcome = UNVERIFIED_EMPTY
    else:
        outcome = RESULTS_FOUND if records else NO_MATCHES
    return {
        "date": search_date.isoformat(), "outcome": outcome, "unique_rows": len(seen_ids),
        "issues": issues, "completion_basis": (
            "explicit page counter" if terminated and total_pages is not None else
            "retried trailing blank pages" if terminated else "none"
        ), "records": list(records.values()),
    }


def document_identity(item):
    guid = item.findtext("guid", "").strip()
    match = re.match(r"^(\d+) - ", item.findtext("title", ""))
    return (match[1] if match else "", guid)


def document_guid(entry):
    return hashlib.md5(document_title(entry).encode()).hexdigest()


def document_title(entry):
    return f"{entry['id']} - {entry['description']} - {entry['date']}"


def git_history(revision="HEAD"):
    """Read only existing Git snapshots; no separate ever-growing publication log."""
    commits = subprocess.check_output(
        ["git", "log", "--first-parent", "--reverse", "--format=%H %cI", revision,
         "--", FEED_FILENAME], cwd=ROOT, text=True,
    ).splitlines()
    if not commits:
        return {}
    revisions = [line.split() for line in commits]
    with tempfile.TemporaryFile() as queries:
        queries.write("".join(f"{sha}:{FEED_FILENAME}\n" for sha, _ in revisions).encode())
        queries.seek(0)
        with subprocess.Popen(
            ["git", "cat-file", "--batch"], cwd=ROOT, stdin=queries, stdout=subprocess.PIPE,
        ) as process:
            evidence = {}
            for sha, timestamp in revisions:
                header = process.stdout.readline().split()
                if header[-1:] == [b"missing"]:
                    continue
                if len(header) != 3 or header[1] != b"blob":
                    raise RuntimeError("Could not read RSS Git history.")
                payload = process.stdout.read(int(header[2]))
                process.stdout.read(1)
                try:
                    root = ET.fromstring(payload)
                except ET.ParseError:
                    print(f"Unreadable historical RSS XML at {sha}.", flush=True)
                    # Legacy snapshots may be malformed. Recognize only unambiguous identity.
                    for item in re.findall(rb"<item>.*?</item>", payload, re.S):
                        match = re.search(rb"<title>(\d+) - ", item)
                        if match:
                            evidence.setdefault(match[1].decode(), {"commit": sha, "at": timestamp, "source": "historical title"})
                    continue
                for receipt in root.findall(f"./channel/{OVERFLOW}"):
                    evidence.setdefault(OVERFLOW_KEY + receipt.attrib["id"], receipt.text)
                for item in root.findall("./channel/item"):
                    image_id, guid = document_identity(item)
                    if guid == STATUS_GUID:
                        timestamp = item.findtext("pubDate")
                        if timestamp:
                            evidence[STATUS_GUID] = timestamp
                        continue
                    for key in (image_id, guid):
                        if key:
                            evidence.setdefault(key, {"commit": sha, "at": timestamp, "source": "historical RSS"})
            if process.wait():
                raise RuntimeError("Could not finish reading RSS Git history.")
    return evidence


def prior_publication(entry, history):
    return history.get(entry["id"]) or history.get(document_guid(entry))


def rss_item(channel, entry, discovered):
    item = ET.SubElement(channel, "item")
    title = document_title(entry)
    ET.SubElement(item, "title").text = title
    ET.SubElement(item, "link").text = entry["link"]
    ET.SubElement(item, "description").text = title
    ET.SubElement(item, "guid", isPermaLink="false").text = document_guid(entry)
    document_date = parse_search_date(entry["date"])
    ET.SubElement(item, "pubDate").text = format_datetime(
        datetime.combine(document_date, datetime.min.time(), tzinfo=timezone.utc)
    )
    ET.SubElement(item, DISCOVERED).text = discovered.isoformat()
    return item


def diagnostic_description(summaries):
    keywords = ", ".join(KEYWORDS)
    lines = [f"Search keywords: {keywords}."]
    for summary in summaries:
        outcome = summary["outcome"]
        lines.append(f"{summary['date']} — {outcome}. {len(summary['records'])} matching documents retrieved; "
                     f"{summary['unique_rows']} unique document rows examined.")
        if outcome in (INCOMPLETE, UNVERIFIED_EMPTY):
            lines.append("The search could not establish whether more matching documents exist.")
        else:
            lines.append(f"Pagination evidence: {summary['completion_basis']}.")
        lines.extend(summary["issues"])
    return "\n".join(lines)


def subscriber_status(summaries, published_by_date):
    paragraphs = []
    for summary in summaries:
        day = datetime.fromisoformat(summary["date"]).date()
        date_label = f"{day:%B} {day.day}, {day.year}"
        matched = len(summary["records"])
        added = published_by_date.get(summary["date"], 0)
        outcome = summary["outcome"]
        sentences = [f"Search for {date_label}."]
        if outcome == UNVERIFIED_EMPTY:
            sentences.append(
                "The Oklahoma Corporation Commission (OCC) search returned no documents. "
                "The OCC search sometimes returns empty results even when documents are available, "
                "so we could not confirm whether any matching documents were available."
            )
        elif outcome == INCOMPLETE:
            sentences.append("We could not complete the OCC search. Additional matching documents may be available.")
        elif outcome == NO_MATCHES:
            sentences.append("The documents returned by OCC did not match the feed’s search criteria.")

        if matched:
            noun, verb = ("document", "was") if matched == 1 else ("documents", "were")
            sentences.append(f"{matched} matching {noun} {verb} retrieved.")
        if added:
            noun, verb = ("document", "was") if added == 1 else ("documents", "were")
            sentences.append(f"{added} new {noun} {verb} added to the feed.")
        else:
            sentences.append("No new documents were added to the feed.")
        paragraphs.append(" ".join(sentences))
    return "\n\n".join(paragraphs)


def write_feed(feed_path, summaries, history, now, approved_ids=None):
    feed_path = Path(feed_path)
    previous = ET.parse(feed_path).getroot()
    if previous.tag != "rss" or previous.find("channel") is None:
        raise ValueError("Current feed is missing its RSS channel.")
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Violation Search Feed"
    ET.SubElement(channel, "link").text = SEARCH_URL
    ET.SubElement(channel, "description").text = "Feed of violations from the Oklahoma Corporation Commission"
    ET.SubElement(channel, "language").text = "en-US"
    build_date = ET.SubElement(channel, "lastBuildDate")
    build_date.text = previous.findtext("./channel/lastBuildDate")

    candidates = []
    seen = set()
    overflow = {
        receipt.attrib["id"]: datetime.fromisoformat(receipt.text)
        for receipt in previous.findall(f"./channel/{OVERFLOW}")
    }
    previous_status = None
    for item in previous.findall("./channel/item"):
        image_id, guid = document_identity(item)
        if guid == STATUS_GUID:
            previous_status = item
            continue
        if not guid or image_id in seen or guid in seen:
            continue
        seen.update(key for key in (image_id, guid) if key)
        stored = item.findtext(DISCOVERED)
        evidence = history.get(image_id) or history.get(guid)
        discovered = datetime.fromisoformat(stored or evidence["at"]) if stored or evidence else now
        if discovered > now - RETENTION:
            if stored is None:
                ET.SubElement(item, DISCOVERED).text = discovered.isoformat()
            candidates.append((discovered, item))

    if approved_ids is not None:
        eligible = {
            entry["id"] for summary in summaries if summary["outcome"] == RESULTS_FOUND
            for entry in summary["records"]
        }
        if approved_ids - eligible:
            raise ValueError("Approved IDs were not all retrieved on complete searches; no feed written.")
    candidate_dates = {}
    for summary in summaries:
        for entry in summary["records"]:
            image_id = entry["id"]
            if approved_ids is not None and (image_id not in approved_ids or summary["outcome"] != RESULTS_FOUND):
                continue
            guid = document_guid(entry)
            if image_id in seen or guid in seen or prior_publication(entry, history):
                continue
            first = overflow.get(image_id)
            if first is None:
                timestamp = history.get(OVERFLOW_KEY + image_id)
                first = datetime.fromisoformat(timestamp) if timestamp else now
            if first <= now - RETENTION:
                continue
            seen.update((image_id, guid))
            candidates.append((first, rss_item(ET.Element("items"), entry, first)))
            candidate_dates[image_id] = summary["date"]

    if approved_ids is not None and not candidate_dates:
        print("No approved unpublished documents remain eligible for the feed.", flush=True)
        return
    ranked = sorted(candidates, key=lambda candidate: candidate[0], reverse=True)
    published_by_date = {}
    for _, item in ranked[:MAX_ITEMS]:
        image_id, _ = document_identity(item)
        overflow.pop(image_id, None)
        if image_id in candidate_dates:
            search_day = candidate_dates[image_id]
            published_by_date[search_day] = published_by_date.get(search_day, 0) + 1
        channel.append(item)
    for first, item in ranked[MAX_ITEMS:]:
        image_id, guid = document_identity(item)
        if image_id and image_id not in history and guid not in history:
            overflow[image_id] = first
    for image_id, first in sorted(overflow.items()):
        if first > now - RETENTION:
            ET.SubElement(channel, OVERFLOW, id=image_id).text = first.isoformat()
    print(f"New RSS document items added by search date: {published_by_date}", flush=True)
    status = ET.SubElement(channel, "item")
    ET.SubElement(status, "title").text = "OCC Violation Feed — Search Status"
    ET.SubElement(status, "link").text = SEARCH_URL
    ET.SubElement(status, "description").text = subscriber_status(summaries, published_by_date)
    ET.SubElement(status, "guid", isPermaLink="false").text = STATUS_GUID
    # Keep the status identity and publication timestamp stable across updates.
    status_date = (
        previous_status.findtext("pubDate") if previous_status is not None
        else history.get(STATUS_GUID)
    )
    if status_date:
        ET.SubElement(status, "pubDate").text = status_date

    tree = ET.ElementTree(rss)
    ET.indent(tree, space="  ")
    ET.indent(previous, space="  ")
    if ET.tostring(previous) == ET.tostring(rss):
        return
    build_date.text = format_datetime(now)
    with tempfile.NamedTemporaryFile(dir=feed_path.parent, delete=False) as output:
        temporary_path = Path(output.name)
        try:
            tree.write(output, encoding="utf-8", xml_declaration=True)
            output.close()
            temporary_path.chmod(feed_path.stat().st_mode & 0o777)
            temporary_path.replace(feed_path)
        finally:
            temporary_path.unlink(missing_ok=True)


def collect_searches(dates):
    with requests.Session() as session:
        try:
            login(session)
        except (requests.RequestException, ValueError) as exc:
            return [{
                "date": day.isoformat(), "outcome": INCOMPLETE, "unique_rows": 0,
                "issues": [f"OCC authentication failed ({type(exc).__name__})."],
                "completion_basis": "none", "records": [],
            } for day in dates]

        summaries = []
        for index, day in enumerate(dates):
            if index:
                time.sleep(10)
            print(f"Searching {day.isoformat()}", flush=True)
            summaries.append(scrape_all_pages(session, day))
        return summaries


def recovery_manifest(summaries, history, feed_path):
    evidence = dict(history)
    for item in ET.parse(feed_path).getroot().findall("./channel/item"):
        image_id, guid = document_identity(item)
        if guid == STATUS_GUID:
            continue
        for key in (image_id, guid):
            if key:
                evidence.setdefault(key, {"source": "current RSS"})
    documents = {}
    for summary in summaries:
        for entry in summary["records"]:
            record = documents.setdefault(entry["id"], {
                **entry, "guid": document_guid(entry), "prior_publication": prior_publication(entry, evidence),
                "searches": [],
            })
            record["searches"].append({"date": summary["date"], "outcome": summary["outcome"]})
    return {"dates": [{key: value for key, value in summary.items() if key != "records"}
                      for summary in summaries], "documents": list(documents.values())}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--collect", type=Path, help="Save results for a later feed transaction.")
    parser.add_argument("--apply", type=Path, help="Apply saved results to the current feed snapshot.")
    parser.add_argument("--manifest", type=Path, help="Write a read-only recovery report.")
    args = parser.parse_args()
    test_date, start, end = (os.getenv(key, "").strip() for key in ("TEST_DATE", "START_DATE", "END_DATE"))
    dates = search_dates(test_date, start, end)
    explicit_dates = bool(test_date or start)
    mode = os.getenv("SEARCH_MODE", "")
    approved_ids = None
    if mode == "publish":
        approved_ids = set(re.split(r"[\s,]+", os.getenv("APPROVED_IDS", "").strip()))
        if not explicit_dates or any(not value.isdecimal() for value in approved_ids):
            parser.error("Historical publishing requires explicit dates and a list of approved document IDs.")
        if len(approved_ids) > MAX_ITEMS:
            parser.error("Publish no more than 200 approved documents per batch.")
    elif mode not in ("", "test") or (mode == "test" and not explicit_dates):
        parser.error("Test mode requires explicit dates.")

    read_only = explicit_dates and approved_ids is None
    if read_only and args.apply:
        parser.error("Read-only searches cannot apply results.")
    feed_path = ROOT / FEED_FILENAME
    if args.apply:
        summaries = json.loads(args.apply.read_text())
        if explicit_dates and [summary["date"] for summary in summaries] != [day.isoformat() for day in dates]:
            parser.error("Collected results differ from the approved dates.")
    else:
        summaries = collect_searches(dates)
        print(diagnostic_description(summaries), flush=True)
    if args.collect:
        args.collect.write_text(json.dumps(summaries))
    if args.manifest or read_only:
        history = git_history(os.getenv("HISTORY_REF", "HEAD"))
        manifest = recovery_manifest(summaries, history, feed_path)
        if args.manifest:
            args.manifest.write_text(json.dumps(manifest, indent=2) + "\n")
        else:
            print(json.dumps(manifest, indent=2), flush=True)
    if not read_only and not args.collect:
        write_feed(feed_path, summaries, git_history(), datetime.now(timezone.utc), approved_ids)


if __name__ == "__main__":
    main()
