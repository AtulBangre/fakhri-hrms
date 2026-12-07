# Document font

`NotoSans-Regular.ttf`, `NotoSans-Bold.ttf` and `NotoSans-Italic.ttf` (SIL Open Font License,
see `OFL.txt`; from https://github.com/notofonts/latin-greek-cyrillic).

The same files are used twice so a printed document and its PDF look identical:

* `app/pdf.py` embeds them in payslip, F&F and letter PDFs (this is what lets PDFs print `₹`);
* `app/static/css/app.css` loads them as the "Doc Sans" web font for the on-screen and printed view.

If the files are ever missing, PDFs fall back to Helvetica (`₹` becomes `Rs`) instead of failing.

# Interface font

The interface uses the same font production always has: the device's own UI font
(`-apple-system` / SF Pro on Mac and iPhone), then Inter, then `system-ui`, Segoe UI and Roboto.
Body text is 14 px.

Inter (SIL Open Font License, see `OFL-Inter.txt`; https://github.com/rsms/inter, release 4.0) is
self-hosted so no page calls Google Fonts. Only two weights are used, 400 for text and 500 for
headings and emphasis, so the interface never shows bold:

| File | Weight |
| --- | --- |
| `inter-400.woff2` | 400 (also serves 100–399) |
| `inter-500.woff2` | 500 (also serves 600–900, so a bold request renders Medium) |
| `inter-400italic.woff2` | italic |

The files are the release's `web/Inter-*.woff2`, unchanged. Browsers try `local("Inter")`
first, and Mac and iPhone never download them because SF Pro comes first in `--font-body`.
