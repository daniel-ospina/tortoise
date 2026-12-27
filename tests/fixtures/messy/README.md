# Messy-file fixtures (#17486)

Small real binary fixtures for the legacy/OpenDocument spreadsheet readers.

- `assumptions.xls` — generated with `xlwt` (Excel 97-2003 OLE2 workbook).
- `model.ods` — generated with `odfpy` (OpenDocument spreadsheet).
- `binary.xlsb` — copied from `dimastbk/python-calamine` `tests/data/base.xlsb`
  (MIT licensed), used as a real Excel binary workbook fixture.
- `meeting.vtt` / `meeting.srt` — small meeting transcripts with speaker
  turns and timestamps.
- `scanned_invoice.pdf` — an image-only PDF (no text layer) generated with
  Pillow, used to exercise the bounded OCR fallback end to end.

The test also builds `.xlsm` in memory (OOXML + macros content type) so the
macro-enabled route is exercised without committing a macro payload.
