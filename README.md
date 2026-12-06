# Set up and test TITAN Sandbox on GitHub

This folder is a local hardware repository with the TITAN workflow kit installed. It includes a clean hardware module at `rtl/good_mac.sv` and a sample design record at `docs/adrs/ADR-0001-systolic-pe-mac-pipeline.md`.

## 1. Log in to GitHub once

Connect your terminal to your GitHub account:

```bash
gh auth login
```

## 2. Create and push this repository to your GitHub account

Create a private repository on GitHub, push `main`, and set up labels, branch rules, and the project board:

```bash
cd ~/titan-kit-sandbox
gh repo create titan-kit-sandbox --private --source=. --remote=origin --push
GH_TOKEN="$(gh auth token)" python3 .titan/scripts/bootstrap_repo.py
```

If `bootstrap_repo.py` says your token lacks Projects v2 permission, run `gh auth refresh -s project` and rerun that line, or skip it since pull request checks still work.

## 3. Add your Gemini key on GitHub for optional AI review questions

Skip this step to use default offline review questions. Run this command inside `~/titan-kit-sandbox` and paste your Gemini API key at the prompt:

```bash
gh secret set GEMINI_API_KEY
```

## 4. Test how a pull request catches a hardware bug

Create a branch with a sample module that has an accidental latch bug, push the branch, and open a pull request:

```bash
cd ~/titan-kit-sandbox
git checkout -b test-latch-bug
cp /home/oliver/TITAN/fixtures/rtl/latch_bug.sv rtl/latch_bug.sv
git add rtl/latch_bug.sv
git commit -m "test(rtl): add module with accidental latch"
git push -u origin test-latch-bug
gh pr create --title "test(rtl): intentional latch check" --body "Testing TITAN lint gate."
```

Open the pull request link that `gh pr create` prints. GitHub Actions checks `rtl/latch_bug.sv` and blocks the pull request when it finds the accidental latch on `data_out`.
