# Running the AI Coach Eval Kit

A step-by-step guide for people who don't usually write code. It takes about 15 minutes to set up the first time.

## What you need

- **A computer** (Mac, Windows or Linux) where you can install software.
- **Python 3.9 or newer.** Check by opening a terminal (step 2) and typing `python3 --version`. If you don't have it, download it from [python.org](https://www.python.org/downloads/). On Windows, tick **"Add Python to PATH"** during install.
- **An Anthropic API key.** This is separate from a Claude.ai subscription. Create one in the [Anthropic Console](https://console.anthropic.com/) under **API Keys**, and add some credit under **Billing**. API use is billed per use, so start small (see "What it costs" below).

## 1. Download the kit

On this repo's main page, click the green **Code** button, then **Download ZIP**. Unzip it somewhere easy to find, like your Desktop.

## 2. Open a terminal in the kit's folder

- **Mac:** open the **Terminal** app, type `cd ` (with a space), drag the unzipped folder into the window, and press Return.
- **Windows:** open the unzipped folder in File Explorer, click the address bar, type `cmd`, and press Enter.

Every command below is typed into this window, followed by Return or Enter.

## 3. Install and add your key

Install the one package the kit needs:

```bash
pip install anthropic
```

(If that fails, try `pip3 install anthropic` or `python3 -m pip install anthropic`.)

Then give the kit your API key. Replace `your-key` with the key from the Console.

- **Mac or Linux:** `export ANTHROPIC_API_KEY="your-key"`
- **Windows:** `set ANTHROPIC_API_KEY=your-key`

You need to set the key again each time you open a new terminal window. Never put your key in a file you upload to GitHub.

## 4. Check the setup (free)

```bash
python3 eval_coach.py --dry-run --runs 1
```

This runs all eight personas with simulated responses. It makes no API calls and costs nothing. If it finishes with a "Report:" line, everything is installed correctly. The scores in a dry run are placeholders, so ignore them.

(On Windows, use `python` instead of `python3` if `python3` isn't found.)

## 5. Run one real conversation

```bash
python3 eval_coach.py --persona answer_seeker --runs 1
```

This runs one real conversation and scores it. Open the transcript it writes in `results/<date-time>/transcripts/` and read it. Does the conversation look realistic? Do the judge's quotes and scores seem fair? Check your usage in the Console to see what one conversation cost.

To see all persona names: `python3 eval_coach.py --list-personas`

## 6. Run the full suite and save a baseline

```bash
python3 eval_coach.py --save-baseline
```

This runs all 24 conversations (8 personas, 3 times each) and saves the average scores to `baseline.json`.

## 7. Change the coach and compare

Edit `coach_skill.md`, for example to fix a gap you found, then run:

```bash
python3 eval_coach.py
```

The new report shows each dimension's score next to the baseline, with the change.

## Reading the results

Each run creates a folder in `results/` named with the date and time:

| File | What it shows |
| --- | --- |
| `summary.md` | Pass or fail, average scores, comparison with the baseline, scores by persona, failure causes, and which conversations to read first |
| `scores.csv` | One row per conversation; opens in Excel or Google Sheets |
| `transcripts/` | Every conversation in full, with the judge's scores, quoted evidence and reasons |

In the transcripts, the judge's evidence column notes whether each quote was found word for word in the conversation. A quote marked **no** means the judge may have paraphrased or invented it, so check that score yourself.

## Calibrating the judge

Before trusting the judge's scores, check that it agrees with you. The steps are in [`docs/eval-kit.md`](docs/eval-kit.md), section 4. In short: hand-score 10 transcripts in a copy of `hand_scores_template.csv`, then run:

```bash
python3 eval_coach.py --calibrate my_hand_scores.csv results/<date-time>
```

## Changing the models

By default the coach and the simulated learners run on `claude-sonnet-5-5` and the judge runs on `claude-opus-5-5`, so the coach isn't grading itself. To change them:

```bash
python3 eval_coach.py --coach-model claude-haiku-5-5 --judge-model claude-opus-5-5
```

## Editing the personas or the rubric

All persona prompts, rubric anchors and the judge prompt live in [`docs/eval-kit.md`](docs/eval-kit.md). The script reads them from there, so edit that file and rerun. Keep each prompt inside its ```` ```text ```` block under its `###` heading.

## What it costs

Each conversation is up to 12 back-and-forth turns plus one judge call, so the full 24-conversation suite makes several hundred API calls. The exact cost depends on the models and how long the conversations run. Run one persona first (step 5), check the cost in the Console, and multiply by 24 to estimate a full run. Dry runs are always free.

## If something goes wrong

| Message | Fix |
| --- | --- |
| `ANTHROPIC_API_KEY isn't set` | Repeat the key step in section 3 in the same terminal window |
| `The anthropic package isn't installed` | Run `pip install anthropic` again |
| `python3: command not found` | Use `python`, or reinstall Python with "Add to PATH" ticked |
| `API error ... retrying` | Usually a rate limit; the script waits and retries on its own |
| `Not scored` for a conversation | The judge's reply wasn't valid twice in a row; rerun that persona |
