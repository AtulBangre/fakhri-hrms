# Document font

`NotoSans-Regular.ttf`, `NotoSans-Bold.ttf` and `NotoSans-Italic.ttf` (SIL Open Font License,
see `OFL.txt`; from https://github.com/notofonts/latin-greek-cyrillic).

The same files are used twice so a printed document and its PDF look identical:

* `app/pdf.py` embeds them in payslip, F&F and letter PDFs (this is what lets PDFs print `₹`);
* `app/static/css/app.css` loads them as the "Doc Sans" web font for the on-screen and printed view.

If the files are ever missing, PDFs fall back to Helvetica (`₹` becomes `Rs`) instead of failing.
