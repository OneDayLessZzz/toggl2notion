import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import pendulum
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import toggl
from notion_helper import NotionHelper


NOW = pendulum.datetime(2025, 6, 30, 12, tz=toggl.TZ)


def entry(key, date=NOW):
    return {
        "id": key, "project_id": 12, "workspace_id": 4, "description": "private note",
        "start": date.subtract(minutes=15).to_iso8601_string(),
        "stop": date.to_iso8601_string(), "tags": ["test tag"],
    }


def row(key, date):
    return {"properties": {"Id": {"number": key}, "时间": {"date": {"start": date}}}}


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.notion = Mock(time_database_id="time")
        self.notion.get_relation_id.return_value = "relation"
        self.notion.query.side_effect = self.query
        self.saved = {1: row(1, NOW.subtract(days=52).to_iso8601_string())}
        self.entries = [entry(1, NOW.subtract(days=52)), entry(2), entry(3)]
        self.notion.create_page.side_effect = self.create
        self.session = Mock(spec=requests.Session)
        self.session.get.side_effect = self.get
        self.logs = io.StringIO()
        pause = patch("toggl.time.sleep")
        pause.start()
        self.addCleanup(pause.stop)

    def query(self, **kw):
        if kw.get("sorts"):
            rows = list(self.saved.values())[-1:]
        else:
            keys = [v["number"]["equals"] for v in kw["filter"]["or"]]
            rows = [self.saved[k] for k in keys if k in self.saved]
        return {"results": rows, "has_more": False}

    def create(self, parent, properties, icon):
        key = properties["Id"]["number"]
        self.assertNotIn(key, self.saved)
        self.saved[key] = {"properties": properties}

    def get(self, url, params, timeout):
        if url.endswith("/me/time_entries"):
            start, end = [pendulum.parse(params[k]) for k in ("start_date", "end_date")]
            self.assertLessEqual(end, start.add(days=14))
            data = [e for e in self.entries if start <= pendulum.parse(e["start"]) <= end]
        elif url.endswith("/me/projects"):
            data = [{"id": 12, "name": "🍎Test", "client_id": 3}]
        elif url.endswith("/me/clients"):
            data = [{"id": 3, "name": "Example"}]
        else:
            self.fail("Unexpected metadata request")
        response = Mock()
        response.json.return_value = data
        return response

    def sync(self, **kw):
        with redirect_stdout(self.logs):
            return toggl.insert_to_notion(self.notion, self.session, NOW, **kw)

    def test_backfill_boundaries_mapping_and_second_run(self):
        self.entries.extend([
            entry(4, NOW.subtract(days=40).start_of("day").add(minutes=15)),
            entry(5, NOW.subtract(days=51)), entry(3),
            dict(entry(6), stop=None), dict(entry(7), project_id=None),
        ])
        self.assertEqual(self.sync(), 4)
        self.assertEqual(list(self.saved), [1, 5, 4, 2, 3])
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.notion.create_page.call_count, 4)
        self.assertNotIn("private note", self.logs.getvalue())
        props = self.saved[2]["properties"]
        self.assertEqual(props["备注"]["rich_text"][0]["text"]["content"], "private note")
        self.assertEqual(props["时间"]["date"]["time_zone"], "Asia/Shanghai")
        self.assertTrue({"Client", "Project", "标签"} <= props.keys())
        self.assertEqual(self.notion.get_date_relation.call_args.args[1], NOW)
        for path in ("/me/projects", "/me/clients"):
            self.assertEqual(sum(c.args[0].endswith(path) for c in self.session.get.call_args_list), 1)

    def test_read_only_never_creates_relations_or_pages(self):
        self.assertEqual(self.sync(dry_run=True), 0)
        self.assertIn("pending: 2", self.logs.getvalue())
        self.notion.get_relation_id.assert_not_called()
        self.notion.create_page.assert_not_called()

    def test_empty_database_and_multiple_id_batches(self):
        self.saved.clear()
        self.entries = [entry(i) for i in range(101)]
        self.assertEqual(self.sync(), 101)
        self.assertEqual(self.sync(), 0)

    def test_interrupted_after_commit_resumes_without_duplicate(self):
        def lost_response(**kwargs):
            self.create(**kwargs)
            raise TimeoutError
        self.notion.create_page.side_effect = lost_response
        with self.assertRaises(TimeoutError):
            self.sync()
        self.notion.create_page.side_effect = self.create
        self.assertEqual(self.sync(), 1)
        self.assertEqual(list(self.saved), [1, 2, 3])

    def test_unconfirmed_creates_fail_without_second_post(self):
        self.notion.create_page.side_effect = None
        with self.assertRaisesRegex(RuntimeError, "read-back"):
            self.sync()
        self.assertEqual(self.notion.create_page.call_count, 2)
        self.assertIn("Unconfirmed: 2", self.logs.getvalue())

    def test_no_blind_post_retry(self):
        helper = Mock()
        helper.client.pages.create.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            NotionHelper.create_page(helper, {}, {}, {})
        helper.client.pages.create.assert_called_once()

    def test_failed_api_never_looks_successful(self):
        self.session.get.side_effect = None
        self.session.get.return_value.raise_for_status.side_effect = requests.HTTPError()
        with self.assertRaises(requests.HTTPError):
            self.sync()
        self.notion.create_page.assert_not_called()

    def test_notion_cursor(self):
        self.notion.query.side_effect = [
            {"results": [self.saved[1]], "has_more": True, "next_cursor": "next"},
            {"results": [row(2, "")], "has_more": False},
        ]
        self.assertEqual(toggl.existing_ids(self.notion, self.entries), {1, 2})
        self.assertEqual(self.notion.query.call_args.kwargs["start_cursor"], "next")

    def test_truncated_window_is_split(self):
        self.entries = [entry(i, NOW.subtract(minutes=i)) for i in range(1, 1002)]
        with patch.object(toggl, "toggl_get", side_effect=[
            self.entries[:1000], self.entries[500:], self.entries[:501],
        ]) as fetch:
            rows = toggl.fetch_entries(self.session, NOW.subtract(days=1), NOW)
        self.assertEqual(len(rows), 1001)
        self.assertEqual(fetch.call_args_list[1].kwargs["end_date"],
                         fetch.call_args_list[2].kwargs["start_date"])


if __name__ == "__main__":
    unittest.main()
