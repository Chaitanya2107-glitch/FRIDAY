# FRIDAY science diagnostics and OCR

## Weekly review

Say **What could I not do this week?** to see the most frequent groups in the past seven days. Say **Make a work order** to create `docs/work_orders/YYYY-MM-DD.md`. The dated file keeps your edits if you run the command again. The [sample work order](work_orders/example.md) uses the bundled fixture log.

The local log at `memory/computation/failures.jsonl` keeps the input, area, attempted route or action, reason, and UTC timestamp. It records unsupported commands and solver requests, tool errors, and corrections you teach FRIDAY. Older undated rows stay in the log. Set `FRIDAY_FAILURE_REDACT=true` to mask numbers and likely title-case names. Set `FRIDAY_FAILURE_NAMES` to a comma-separated list for names that may appear in other forms. The settings apply to future entries. Review the examples before pasting a work order into Codex.

The work order is the runtime's only upgrade output. A runtime write guard protects the source checkout and blocks direct Codex and Git mutation commands. Runtime data stays under the configured memory and log folders. The dated Markdown report uses an exclusive, narrowly scoped write. You run Codex, review the diff, run the gate, and make any commit or merge yourself.

From the repository root, run the gate in a Windows desktop session. It checks full pytest, the science golden cases, full pytest with `--llm-off`, and the offline voice style lint. It compares individual test results and identities with the accepted baseline, along with the golden pass rate. Use `--accept` to save a passing result. The initial acceptance requires a clean run. The baseline is local at `memory/computation/upgrade_baseline.json`.

```powershell
.\venv\Scripts\python.exe -B tools\upgrade\gate.py
.\venv\Scripts\python.exe -B tools\upgrade\gate.py --accept
```

## Solve a captured problem

On Windows, press **Ctrl+Shift+Alt+O** or say **Solve what is on my screen**. Drag around the problem in the preview and choose **Read selection**. Check each symbol under **I read:**, edit the text if needed, then select **Confirm and solve**. For an uncertain reading, retake the capture or type the problem into the empty field. Handwriting is unreliable. The result shows the verification status and working from the local science solver.

On a paired Android phone, share a photo to **Share to FRIDAY** and choose **Scan problem on laptop**. The companion resizes the scan to at most 1,800 pixels on its longest side and sends it to the paired laptop through the signed P4 connection. The laptop keeps the image in the `ocr` subfolder of quarantine, excluded from search. Keep the companion connection on for the **I read:** notification. Open **Review** to check or edit the text, or use **Type and solve** to enter the problem in a quick reply. Only a confirmation from the same phone can produce the result notification. Reviews expire after 15 minutes.

Recognition and solving run locally on the laptop. Images and recognized text stay on your paired devices. FRIDAY uses installed OCR components and a preinstalled local checkpoint for optional equation recognition.

## Windows installation

1. Install OpenCV in FRIDAY's Python environment.

   ```powershell
   .\venv\Scripts\python.exe -m pip install opencv-python-headless
   ```

2. Install Tesseract for Windows with the English (`eng`) language pack. Add the installed folder to `PATH`, or set `TESSERACT_EXE` to the executable's full local path. Run these in the PowerShell session you use to start FRIDAY. [Tesseract installation guide](https://tesseract-ocr.github.io/tessdoc/Installation.html#windows) · [UB Mannheim Windows installer](https://github.com/UB-Mannheim/tesseract/wiki)

   ```powershell
   $env:TESSERACT_EXE = 'C:\Program Files\Tesseract-OCR\tesseract.exe'
   & $env:TESSERACT_EXE --version
   & $env:TESSERACT_EXE --list-langs
   ```

3. For optional equation recognition on desktop, install `pix2tex` and download `weights.pth` from its official release to a local folder. Start FRIDAY from the same session and choose **Equation OCR (optional)**. Pix2tex provides no confidence score, so type the approved expression before solving. [pix2tex 0.1.4](https://pypi.org/project/pix2tex/0.1.4/) · [Official weights](https://github.com/lukas-blecher/LaTeX-OCR/releases/tag/v0.0.1)

   ```powershell
   .\venv\Scripts\python.exe -m pip install pix2tex==0.1.4
   $env:PIX2TEX_CHECKPOINT = 'C:\Path\To\weights.pth'
   ```

## OCR measurement

Run the synthetic reference set with `--llm-off`. It renders six printed equations, three numeric tables and three JPEGs with a simulated 4–5° tilt and uneven lighting. Exact match ignores equation spacing and repeated spaces in table columns. Character similarity measures the agreement of the same normalized text. [OCR fixtures and measurement](../tests/test_science_ocr.py)

Measured on Windows with OpenCV 4.14.0 and Tesseract 5.5.3 using English data.

| Sample | Exact matches | Mean character similarity |
| --- | ---: | ---: |
| Printed equations | 3/6 | 91.9% |
| Numeric tables | 1/3 | 96.3% |
| Tilted JPEGs | 3/3 | 100.0% |

```powershell
.\venv\Scripts\python.exe -B -m pytest -s --llm-off tests/test_science_ocr.py
```
