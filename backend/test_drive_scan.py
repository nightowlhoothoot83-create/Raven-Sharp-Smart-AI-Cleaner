"""Offline tests for bounded, read-only Drive enumeration."""

import unittest

from drive_scan import FOLDER_MIME, list_drive_scan_items


class DriveScanPagesTests(unittest.IsolatedAsyncioTestCase):
    async def test_follows_cursor_even_when_middle_page_empty(self):
        requests = []
        responses = iter([
            {"files": [{"id": "one"}], "nextPageToken": "two-page"},
            {"files": [], "nextPageToken": "three-page"},
            {"files": [{"id": "one"}, {"id": "two"}, {"id": "dir", "mimeType": FOLDER_MIME}]},
        ])

        async def fetch(params):
            requests.append(params)
            return next(responses)

        files, complete, pages, sample_ids = await list_drive_scan_items(fetch)
        self.assertEqual([f["id"] for f in files], ["one", "two"])
        self.assertTrue(complete)
        self.assertEqual(pages, 3)
        self.assertEqual(sample_ids, {"one"})
        self.assertEqual([p.get("pageToken") for p in requests], [None, "two-page", "three-page"])
        self.assertIn("nextPageToken", requests[0]["fields"])

    async def test_restricts_folder_query_and_results(self):
        async def fetch(params):
            self.assertIn("'my-folder_123' in parents", params["q"])
            return {"files": [
                {"id": "match", "parents": ["my-folder_123"]},
                {"id": "wrong", "parents": ["different-folder"]},
                {"id": "no_parent_record"},
            ]}

        files, complete, _, _ = await list_drive_scan_items(fetch, "my-folder_123")
        self.assertEqual([f["id"] for f in files], ["match"])
        self.assertTrue(complete)
        with self.assertRaises(ValueError):
            await list_drive_scan_items(fetch, "bad' or trashed=true")

    async def test_page_and_file_limits_are_reported(self):
        async def fetch(params):
            return {"files": [{"id": "one"}, {"id": "two"}], "nextPageToken": "more"}

        files, complete, pages, _ = await list_drive_scan_items(fetch, max_files=1)
        self.assertEqual(len(files), 1)
        self.assertFalse(complete)
        self.assertEqual(pages, 1)

        _, complete, pages, _ = await list_drive_scan_items(fetch, max_pages=1)
        self.assertFalse(complete)
        self.assertEqual(pages, 1)

    async def test_repeated_cursor_is_incomplete(self):
        async def fetch(params):
            return {"files": [], "nextPageToken": "same"}

        _, complete, pages, _ = await list_drive_scan_items(fetch)
        self.assertFalse(complete)
        self.assertEqual(pages, 2)

    async def test_provider_incomplete_search_is_propagated(self):
        async def fetch(params):
            return {"files": [{"id": "one"}], "incompleteSearch": True}

        _, complete, _, _ = await list_drive_scan_items(fetch)
        self.assertFalse(complete)


if __name__ == "__main__":
    unittest.main()
