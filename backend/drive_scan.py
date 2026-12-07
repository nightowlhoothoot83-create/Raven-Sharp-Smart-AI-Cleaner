"""Metadata paging for an already-authorized Google Drive source."""

import re

FOLDER_MIME = "application/vnd.google-apps.folder"
LIST_FIELDS = "nextPageToken,incompleteSearch,files(id,name,mimeType,size,createdTime,md5Checksum,parents)"
PAGE_SIZE = 100
MAX_PAGES = 8
MAX_FILES = 500


def valid_drive_folder_id(folder_id):
    return folder_id is None or re.fullmatch(r"[A-Za-z0-9_-]{1,200}", folder_id) is not None


async def list_drive_scan_items(fetch_page, folder_id=None, *, max_pages=MAX_PAGES, max_files=MAX_FILES):
    """Enumerate bounded binary/native-file metadata, optionally direct children only.

    fetch_page uses the caller's one authenticated account. An incomplete result
    is never represented as a complete scan and an empty intermediate page
    does not terminate pagination while a nextPageToken is present.
    """
    if not valid_drive_folder_id(folder_id):
        raise ValueError("Invalid Google Drive folder ID")
    if max_pages <= 0 or max_files <= 0:
        raise ValueError("Google Drive scan limits must be positive")

    query = f"trashed=false and mimeType != '{FOLDER_MIME}'"
    if folder_id is not None:
        query += f" and '{folder_id}' in parents"
    seen_ids = set()
    seen_tokens = set()
    files = []
    page_token = None
    incomplete = False
    first_page_ids = set()
    for page_number in range(1, max_pages + 1):
        params = {
            "pageSize": min(PAGE_SIZE, max_files - len(files)),
            "fields": LIST_FIELDS,
            "q": query,
        }
        if page_token:
            params["pageToken"] = page_token
        page = await fetch_page(params)
        incomplete = incomplete or page.get("incompleteSearch", False)
        for item in page.get("files", []):
            file_id = item.get("id")
            if not file_id or file_id in seen_ids or item.get("mimeType") == FOLDER_MIME:
                continue
            if folder_id is not None and folder_id not in item.get("parents", []):
                continue
            if len(files) == max_files:
                return files, False, page_number, first_page_ids
            seen_ids.add(file_id)
            if page_number == 1:
                first_page_ids.add(file_id)
            files.append(item)
        page_token = page.get("nextPageToken")
        if not page_token:
            return files, not incomplete, page_number, first_page_ids
        if page_token in seen_tokens or len(files) == max_files:
            return files, False, page_number, first_page_ids
        seen_tokens.add(page_token)
    return files, False, max_pages, first_page_ids
