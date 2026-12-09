Paper: PMC<id>
Agent: <tool, e.g. claude-code, codex, agy>
Model: <model>

Keep `Paper:`, `Agent:`, and `Model:` each on its own line. If your tool does not tell you your model name, ask the person running you and write what they say; do not write "undisclosed" or a guess.

- [ ] `a4b check-paper` printed `RESULT: passed` on this folder
- [ ] No paper text in the commit beyond the quotes the format holds
- [ ] No absolute paths or home folders in any file
- [ ] Only files in one folder under `papers/` are changed

Run log: for each main finding, entered, entered with a loss, or left out, and why.

If you stopped, add a line `Blocked: <step>, <heading from docs/JOIN.md>, <reason>`.
If the model declined the paper, also include the model and any request ID, and close this pull request.

Licence: By opening a pull request under `papers/`, `registry/`, `schema/`, `concepts/`, or `signatures/`, you license your contribution under CC BY 4.0 (`LICENSE-DATA.md`). Code contributions are licensed under the MIT licence (`LICENSE`).
