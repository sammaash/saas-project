"""Request class for the prospect-audit upload (T1039).

Two things differ from every other request, and only for ``POST /prospect-audit`` by a signed-in
admin session:

* the body may be as large as the upload limit (the app-wide cap is 1 MB);
* uploaded files are kept in memory, never spooled to a temporary file: nothing a prospect sends
  is ever written to disk.

Anonymous requests keep the app-wide 1 MB cap, so the larger limit is not an unauthenticated
surface. CSRF and the admin guard are unchanged.
"""

from __future__ import annotations

import io

from flask import Request, session

from saas.chat_export import MAX_UPLOAD_BYTES

PATH = "/prospect-audit"
#: The upload limit plus room for the multipart framing and the form fields.
REQUEST_LIMIT = MAX_UPLOAD_BYTES + 512 * 1024


class AdminRequest(Request):
    def _is_audit_upload(self) -> bool:
        return self.method == "POST" and self.path == PATH

    @property
    def max_content_length(self) -> int | None:
        if self._is_audit_upload() and session.get("user_id"):
            return REQUEST_LIMIT
        return Request.max_content_length.fget(self)  # type: ignore[attr-defined]

    @max_content_length.setter
    def max_content_length(self, value: int | None) -> None:  # pragma: no cover - Flask >= 3.1
        self._max_content_length = value

    def _get_file_stream(self, total_content_length, content_type, filename=None,
                         content_length=None):
        if self._is_audit_upload():
            return io.BytesIO()
        return super()._get_file_stream(total_content_length, content_type, filename,
                                        content_length)
