"""Bounded, streaming multipart reader for file uploads.

Starlette's form parser spools the whole upload to a temp file before the endpoint
runs, so a size check afterwards is too late. This reader consumes the raw request
stream itself, keeps only the ``file`` part in memory, and aborts as soon as the file
exceeds ``max_file_bytes`` or the whole body exceeds ``max_body_bytes``, whatever the
``Content-Length`` header says (it may be missing, as with chunked encoding, or wrong).
Nothing is written to disk.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from python_multipart.multipart import MultipartParser, parse_options_header


class UploadTooLarge(Exception):
    pass


class InvalidUpload(Exception):
    pass


@dataclass
class _State:
    max_file_bytes: int
    field_name: bytes
    header_field: bytearray = field(default_factory=bytearray)
    header_value: bytearray = field(default_factory=bytearray)
    headers: dict[bytes, bytes] = field(default_factory=dict)
    capturing: bool = False
    done: bool = False
    filename: str | None = None
    data: bytearray = field(default_factory=bytearray)

    def on_part_begin(self) -> None:
        self.headers = {}

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self.header_field += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self.header_value += data[start:end]

    def on_header_end(self) -> None:
        self.headers[bytes(self.header_field).lower()] = bytes(self.header_value)
        self.header_field.clear()
        self.header_value.clear()

    def on_headers_finished(self) -> None:
        _, opts = parse_options_header(self.headers.get(b"content-disposition"))
        self.capturing = (
            not self.done and opts.get(b"name") == self.field_name and b"filename" in opts
        )
        if self.capturing:
            self.filename = opts[b"filename"].decode("utf-8", "replace")

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if not self.capturing:
            return
        self.data += data[start:end]
        if len(self.data) > self.max_file_bytes:
            raise UploadTooLarge

    def on_part_end(self) -> None:
        if self.capturing:
            self.capturing = False
            self.done = True


async def read_multipart_file(
    content_type: str,
    stream: AsyncIterator[bytes],
    *,
    max_file_bytes: int,
    max_body_bytes: int,
    field_name: str = "file",
) -> tuple[str | None, bytes]:
    """Return ``(client filename, file bytes)`` of the first ``field_name`` file part."""
    media_type, params = parse_options_header(content_type)
    if media_type != b"multipart/form-data":
        raise InvalidUpload("Expected a multipart/form-data upload")
    boundary = params.get(b"boundary")
    if not boundary:
        raise InvalidUpload("Missing multipart boundary")

    state = _State(max_file_bytes=max_file_bytes, field_name=field_name.encode())
    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": state.on_part_begin,
            "on_header_field": state.on_header_field,
            "on_header_value": state.on_header_value,
            "on_header_end": state.on_header_end,
            "on_headers_finished": state.on_headers_finished,
            "on_part_data": state.on_part_data,
            "on_part_end": state.on_part_end,
        },
    )
    total = 0
    try:
        async for piece in stream:
            total += len(piece)
            if total > max_body_bytes:
                raise UploadTooLarge
            parser.write(piece)
        parser.finalize()
    except UploadTooLarge:
        raise
    except Exception as exc:
        raise InvalidUpload(f"Malformed multipart body: {exc}") from exc
    if not state.done:
        raise InvalidUpload(f"Missing file field {field_name!r}")
    return state.filename, bytes(state.data)
