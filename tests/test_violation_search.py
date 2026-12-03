import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

import requests
import yaml

import ViolationSearch as nov


DAY = date(2026, 11, 17)
NOW = datetime(2026, 12, 2, 20, tzinfo=timezone.utc)
ROOT = Path(nov.__file__).parent


def record(image_id, description="NOV followup"):
    return {"id": str(image_id), "facility_id": "1", "description": description,
            "date": DAY.isoformat(), "link": f"{nov.SEARCH_URL}/{image_id}"}


def response(entries=(), pager=""):
    rows = "".join(
        f'<tr><td><a href="/doc/{entry["id"]}">View</a></td><td>{entry["id"]}</td>'
        f'<td>1</td><td>{entry["description"]}</td><td></td><td>{entry["date"]}</td></tr>'
        for entry in entries
    )
    html = f'<table id="tablePublicImagingSearchResults"><tbody>{rows}</tbody></table>{pager}'
    return SimpleNamespace(content=html, url=nov.SEARCH_URL)


def summary(entries=(), outcome=nov.RESULTS_FOUND):
    entries = list(entries)
    return {"date": DAY.isoformat(), "outcome": outcome, "unique_rows": len(entries),
            "completion_basis": "fixture", "issues": [], "records": list(entries)}


class PaginationTests(unittest.TestCase):
    def run_search(self, pages, limit=25):
        def portal(session, day, page, attempt):
            results = pages.get(page, response())
            return results[min(attempt - 1, len(results) - 1)] if isinstance(results, list) else results

        with patch.object(nov, "request_search_page", side_effect=portal) as get, \
             patch.object(nov.time, "sleep"), patch.object(nov, "MAX_PAGES", limit):
            return nov.scrape_all_pages(None, DAY), get

    def test_matching_and_nonmatching(self):
        for title, outcome in [("RELEASE REPORTING", nov.RESULTS_FOUND),
                               ("Inspection", nov.NO_MATCHES)]:
            with self.subTest(title=title):
                result, get = self.run_search({
                    0: response([record(1, title)], '<div class="pager">Page 1 of 1</div>'),
                })
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(result["completion_basis"], "explicit page counter")
                self.assertEqual(get.call_count, 1)

    def test_creation_date_search_accepts_a_different_image_date(self):
        entry = dict(record(1), date="2026-11-09")
        result, _ = self.run_search({
            0: response([entry], '<div class="pager">Page 1 of 1</div>'),
        })
        self.assertEqual(result["outcome"], nov.RESULTS_FOUND)
        self.assertEqual(result["date"], "2026-11-17")
        self.assertEqual(result["records"], [dict(entry, link="https://apps.occ.ok.gov/doc/1")])
        channel = ET.Element("channel")
        item = nov.rss_item(channel, result["records"][0], NOW)
        self.assertEqual(item.findtext("pubDate"), "Mon, 09 Nov 2026 00:00:00 +0000")

    def test_empty_retried(self):
        result, get = self.run_search({})
        self.assertEqual(result["outcome"], nov.UNVERIFIED_EMPTY)
        self.assertEqual(get.call_count, 9)

    def test_transient_blank_recovers(self):
        result, get = self.run_search({0: [response(), response([record(1)])]})
        self.assertEqual(result["outcome"], nov.RESULTS_FOUND)
        self.assertEqual(result["completion_basis"], "retried trailing blank pages")
        self.assertEqual(get.call_count, 11)

    def test_blank_gap_is_incomplete_even_with_matches(self):
        result, _ = self.run_search({0: response([record(1)]), 2: response([record(2)])})
        self.assertEqual(result["outcome"], nov.INCOMPLETE)
        self.assertEqual(len(result["records"]), 2)
        self.assertIn("[1]", result["issues"][0])

    def test_skipped_page_breaks_blank_streak(self):
        result, get = self.run_search({2: None, 5: response([record(5)])})
        self.assertEqual(result["outcome"], nov.INCOMPLETE)
        self.assertEqual(len([call for call in get.call_args_list if call.args[2] == 2]), 4)
        self.assertEqual(result["records"][0]["id"], "5")
        self.assertTrue(any("Skipped page indices: [2]" in issue for issue in result["issues"]))

    def test_parser_retries_unrecognized_html(self):
        bad = SimpleNamespace(content="<p>Gateway response</p>", url=nov.SEARCH_URL)
        result, get = self.run_search({0: bad})
        self.assertEqual(result["outcome"], nov.INCOMPLETE)
        self.assertEqual(len([call for call in get.call_args_list if call.args[2] == 0]), 4)

    def test_page_limit_and_repeated_page(self):
        pages = {i: response([record(i)]) for i in range(3)}
        result, _ = self.run_search(pages, limit=3)
        self.assertEqual(result["outcome"], nov.INCOMPLETE)
        self.assertIn("Page limit", result["issues"][0])
        result, _ = self.run_search({0: response([record(1)]), 1: response([record(1)])})
        self.assertEqual(result["outcome"], nov.INCOMPLETE)
        self.assertIn("repeated", result["issues"][0])

    def test_inconsistent_metadata_and_interior_duplicate(self):
        result, _ = self.run_search({
            0: response([record(1)], '<div class="pager">Page 1 of 3</div>'),
            1: response([record(1), record(2)], '<div class="pager">Page 2 of 2</div>'),
        })
        self.assertEqual(result["outcome"], nov.INCOMPLETE)
        self.assertEqual(len(result["records"]), 2)
        self.assertIn("Page count changed", result["issues"][0])

    def test_authentication_failure_is_incomplete(self):
        with patch.object(nov, "login", side_effect=requests.Timeout):
            self.assertEqual(nov.collect_searches([DAY])[0]["outcome"], nov.INCOMPLETE)


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / nov.FEED_FILENAME
        self.path.write_text('<rss version="2.0"><channel /></rss>')

    def documents(self):
        return [item for item in ET.parse(self.path).findall("./channel/item")
                if item.findtext("guid") != nov.STATUS_GUID]

    def test_retention_persists_through_empty_and_incomplete_runs(self):
        entry = record(1)
        nov.write_feed(self.path, [summary([entry])], {}, NOW)
        original = self.documents()[0]
        for outcome, records in [(nov.UNVERIFIED_EMPTY, []), (nov.INCOMPLETE, [entry])]:
            nov.write_feed(self.path, [summary(records, outcome)], {}, NOW + timedelta(hours=71))
            current = self.documents()[0]
            self.assertEqual(current.findtext(nov.DISCOVERED), NOW.isoformat())
            self.assertEqual(current.findtext("guid"), original.findtext("guid"))
            self.assertEqual(current.findtext("pubDate"), "Tue, 17 Nov 2026 00:00:00 +0000")
            all_items = ET.parse(self.path).findall("./channel/item")
            self.assertEqual(sum(item.findtext("guid") == nov.STATUS_GUID for item in all_items), 1)
            description = all_items[-1].findtext("description")
            expected = "sometimes returns empty results" if outcome == nov.UNVERIFIED_EMPTY else "could not complete"
            self.assertIn(expected, description)
            self.assertNotIn(outcome, description)
            self.assertIn(outcome, nov.diagnostic_description([summary(records, outcome)]))
        nov.write_feed(self.path, [summary([entry])], {}, NOW + timedelta(hours=72))
        self.assertEqual(self.documents(), [])
        nov.write_feed(self.path, [summary([entry])], {"1": {"at": NOW.isoformat()}},
                       NOW + timedelta(days=4))
        self.assertEqual(self.documents(), [])

    def test_migration_retains_original_guid_and_uses_git_timestamp(self):
        self.path.write_text('<rss><channel><item><title>1 - NOV - 2026-11-17</title>'
                             '<guid>old-guid</guid><pubDate>original</pubDate></item></channel></rss>')
        first = NOW - timedelta(hours=70)
        nov.write_feed(self.path, [summary([record(1)])],
                       {"1": {"at": first.isoformat()}}, NOW)
        item, = self.documents()
        self.assertEqual(item.findtext("guid"), "old-guid")
        self.assertEqual(item.findtext("pubDate"), "original")
        self.assertEqual(item.findtext(nov.DISCOVERED), first.isoformat())

    def test_status_updates_without_republishing_or_churning_the_feed(self):
        legacy_date = "Wed, 02 Dec 2026 10:01:46 +0000"
        history = {nov.STATUS_GUID: legacy_date}
        self.path.write_text(
            '<rss version="2.0"><channel><item><title>Status: OCC search</title>'
            f'<guid isPermaLink="false">{nov.STATUS_GUID}</guid><pubDate>{legacy_date}</pubDate>'
            '</item></channel></rss>'
        )
        initial = [summary([], nov.UNVERIFIED_EMPTY)]
        nov.write_feed(self.path, initial, history, NOW)
        first = self.path.read_bytes()
        nov.write_feed(self.path, initial, history, NOW + timedelta(hours=1))
        self.assertEqual(self.path.read_bytes(), first)
        nov.write_feed(self.path, [summary([], nov.INCOMPLETE)], {}, NOW + timedelta(hours=2))
        initial_item, = ET.fromstring(first).findall("./channel/item")
        updated_item, = ET.parse(self.path).findall("./channel/item")
        for field in ("guid", "title", "link", "pubDate"):
            self.assertEqual(initial_item.findtext(field), updated_item.findtext(field))
        self.assertEqual(updated_item.findtext("pubDate"), legacy_date)
        self.assertEqual(updated_item.findtext("title"), "OCC Violation Feed — Search Status")
        self.assertEqual(updated_item.findtext("guid"), nov.STATUS_GUID)
        self.assertIn("could not complete", updated_item.findtext("description"))
        self.assertIn("November 17, 2026", updated_item.findtext("description"))
        self.assertNotEqual(self.path.read_bytes(), first)

    def test_brand_new_status_does_not_get_a_publication_date(self):
        nov.write_feed(self.path, [summary([], nov.UNVERIFIED_EMPTY)], {}, NOW)
        status, = ET.parse(self.path).findall("./channel/item")
        self.assertIsNone(status.find("pubDate"))

    def test_expired_or_absent_legacy_items_are_never_reintroduced(self):
        latest = record(1)
        old = record(2)
        root = ET.fromstring('<rss><channel /></rss>')
        item = nov.rss_item(root.find("channel"), latest, NOW)
        item.remove(item.find(nov.DISCOVERED))
        ET.ElementTree(root).write(self.path)
        history = {key: {"at": (NOW - timedelta(hours=73)).isoformat()} for key in ("1", "2")}
        nov.write_feed(self.path, [summary([latest, old])], history, NOW)
        self.assertEqual(self.documents(), [])

    def test_repeated_search_counts_matches_and_only_new_published_items(self):
        def description():
            return ET.parse(self.path).findall("./channel/item")[-1].findtext("description")

        search = [summary([record(1), record(2), record(3)])]
        history = {"3": {"at": NOW.isoformat()}}
        with patch.object(nov, "MAX_ITEMS", 1):
            nov.write_feed(self.path, search, history, NOW)
            self.assertIn("3 matching documents were retrieved.", description())
            self.assertIn("1 new document was added to the feed.", description())
            original = self.documents()[0]
            nov.write_feed(self.path, search, history, NOW + timedelta(hours=4))
            self.assertIn("3 matching documents were retrieved.", description())
            self.assertIn("No new documents were added to the feed.", description())
            stable = self.path.read_bytes()
            nov.write_feed(self.path, search, history, NOW + timedelta(hours=8))
            self.assertEqual(self.path.read_bytes(), stable)
            self.assertEqual(len(self.documents()), 1)
            self.assertEqual(self.documents()[0].findtext("guid"), original.findtext("guid"))
            self.assertEqual(self.documents()[0].findtext(nov.DISCOVERED), original.findtext(nov.DISCOVERED))

    def test_success_with_no_matches_uses_subscriber_language(self):
        description = nov.subscriber_status([summary([], nov.NO_MATCHES)], {})
        self.assertIn("did not match the feed’s search criteria", description)
        self.assertIn("No new documents were added", description)
        self.assertNotIn(nov.NO_MATCHES, description)

    def test_maximum_prioritizes_new_discoveries(self):
        nov.write_feed(self.path, [summary(record(i) for i in range(200))], {}, NOW)
        nov.write_feed(self.path, [summary([record(200)])], {}, NOW + timedelta(hours=1))
        docs = self.documents()
        self.assertEqual(len(docs), 200)
        self.assertEqual(nov.document_identity(docs[0])[0], "200")

    def test_overflow_discovery_is_preserved_and_expires(self):
        early = record(2)
        with patch.object(nov, "MAX_ITEMS", 1):
            nov.write_feed(self.path, [summary([record(1), early])], {}, NOW)
            receipt = ET.parse(self.path).find(f"./channel/{nov.OVERFLOW}")
            self.assertEqual(receipt.attrib["id"], "2")
            self.assertEqual(receipt.text, NOW.isoformat())
            nov.write_feed(self.path, [summary([early])], {nov.OVERFLOW_KEY + "2": NOW.isoformat()},
                           NOW + timedelta(hours=72))
            self.assertEqual(self.documents(), [])
            nov.write_feed(self.path, [summary([early])], {nov.OVERFLOW_KEY + "2": NOW.isoformat()},
                           NOW + timedelta(hours=73))
            self.assertEqual(self.documents(), [])

    def test_recovery_dedup_by_current_id_and_historical_guid(self):
        first, second = record(1), record(2)
        nov.write_feed(self.path, [summary([first])], {}, NOW)
        history = {nov.document_guid(second): {"commit": "prior"}}
        manifest = nov.recovery_manifest(
            [summary([first, second]), summary([second], nov.INCOMPLETE)], history, self.path,
        )
        by_id = {r["id"]: r for r in manifest["documents"]}
        self.assertEqual(len(by_id), 2)
        self.assertEqual(by_id["1"]["prior_publication"]["source"], "current RSS")
        self.assertEqual(by_id["2"]["prior_publication"]["commit"], "prior")
        self.assertEqual(len(by_id["2"]["searches"]), 2)

    def test_publish_requires_approved_ids_and_complete_result(self):
        first, second = record(1), record(2)
        existing = self.path.read_bytes()
        with self.assertRaises(ValueError):
            nov.write_feed(self.path, [summary([first], nov.INCOMPLETE)], {}, NOW, {"1"})
        self.assertEqual(self.path.read_bytes(), existing)
        nov.write_feed(self.path, [summary([first, second])], {}, NOW, {"2"})
        self.assertEqual([nov.document_identity(item)[0] for item in self.documents()], ["2"])

    def test_single_date_and_range_modes_are_read_only(self):
        for env, expected in [
            ({"TEST_DATE": "11/17/2026"}, [DAY]),
            ({"START_DATE": "2026-11-16", "END_DATE": "11/17/2026",
              "SEARCH_MODE": "test"}, [DAY - timedelta(days=1), DAY]),
        ]:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                 patch.object(nov, "ROOT", self.path.parent), patch.object(nov, "git_history", return_value={}), \
                 patch.object(nov, "collect_searches", return_value=[summary([], nov.UNVERIFIED_EMPTY)]) as collect, \
                 patch("sys.argv", ["ViolationSearch.py", "--manifest", str(self.path.with_suffix(".json"))]):
                snapshot = self.path.read_bytes()
                nov.main()
                collect.assert_called_once_with(expected)
                self.assertEqual(self.path.read_bytes(), snapshot)
        with self.assertRaises(ValueError):
            nov.search_dates("", "2026-11-17", "2026-11-16")


class WorkflowTests(unittest.TestCase):
    def test_workflow_contract_and_live_rss(self):
        workflow = yaml.load((ROOT / ".github/workflows/RunViolationSearch.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual([entry["cron"] for entry in workflow["on"]["schedule"]], ["17 2,6,10,14,18,22 * * *"])
        self.assertIn("test_date", workflow["on"]["workflow_dispatch"]["inputs"])
        self.assertEqual(workflow["permissions"]["contents"], "read")
        writer = workflow["jobs"]["publish-feed"]
        self.assertEqual(writer["concurrency"]["group"], "violation-feed-writer")
        self.assertEqual(writer["concurrency"]["cancel-in-progress"], "false")
        self.assertIn("refs/heads/main", writer["if"])
        self.assertIsNotNone(ET.parse(ROOT / nov.FEED_FILENAME).find("channel"))

    def test_conflicting_push_rebuilds_against_concurrent_feed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            remote, writer, concurrent = (base / name for name in ("remote", "writer", "concurrent"))

            def run(cwd, *args, **kwargs):
                return subprocess.check_output(args, cwd=cwd, text=True, stderr=subprocess.PIPE, **kwargs)

            run(base, "git", "init", "--bare", "--initial-branch=main", str(remote))
            run(base, "git", "clone", str(remote), str(writer))
            script = Path(".github/scripts/update-violation-feed.sh")
            for file in (Path("ViolationSearch.py"), script):
                (writer / file).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / file, writer / file)
            (writer / nov.FEED_FILENAME).write_text("<rss><channel /></rss>")
            run(writer, "git", "add", ".")
            run(writer, "git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-m", "Fixture")
            run(writer, "git", "push", "origin", "main")
            run(base, "git", "clone", str(remote), str(concurrent))
            payload = base / "collection.json"
            payload.write_text(json.dumps([summary([record(1)])]))
            nov.write_feed(concurrent / nov.FEED_FILENAME, [summary([record(2)])], {},
                           datetime.now(timezone.utc))
            run(concurrent, "git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-am", "Competing RSS update")
            hook = writer / ".git/hooks/pre-push"
            marker = base / "competing-push"
            hook.write_text('#!/bin/bash\nset -e\n'
                            f'if [[ ! -e "{marker}" ]]; then\n'
                            f'  touch "{marker}"\n'
                            f'  git -C "{concurrent}" push origin main\n'
                            'fi\n')
            hook.chmod(0o755)
            output = run(writer, "bash", str(script), str(payload))
            self.assertIn("Rebuilding from the newest feed", output)
            tree = ET.fromstring(run(concurrent, "git", "--git-dir", str(remote), "show", f"main:{nov.FEED_FILENAME}"))
            self.assertEqual({nov.document_identity(item)[0] for item in tree.findall("./channel/item")
                              if item.findtext("guid") != nov.STATUS_GUID}, {"1", "2"})


if __name__ == "__main__":
    unittest.main()
