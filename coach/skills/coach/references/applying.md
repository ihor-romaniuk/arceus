# Applying the taken lessons

One merge request per touched repository per run, each lesson its own commit. Branch `coach/<the run folder's name>`, so another run opens its own merge requests and a retry of this one finds its own; title and commit subjects carry the ticket key, or `[COACH]` without one, which the person replaces in the title and description later.

**A project repository.** Work in the person's own clone, never in coach's cache. Branch from the default branch, apply each lesson's change, run the repository's own lint or tests for what changed, push, then `coach.py mr <project> <repo> --branch coach/<run> --title "<KEY> …" --description-file FILE`. The description is in `language` of `input.json`: one line per lesson with the merge requests it came from.

**Arceus.** Every `arceus` lesson goes into one open coach pull request against the upstream of the Arceus checkout (registry `arceus`). Look for it with `gh pr list --author @me --search "head:coach/"` there; add commits to its branch when there is one, else branch from the upstream's main and `gh pr create`. Without push rights upstream, push to your fork and open the pull request from it. The description says what the report says each lesson was checked against: the projects of `others` in `input.json` that were read and those that could not be, or that it was checked against none.

**Server-side text** (`server:` targets): give the person the text or command; project notes are pasted in the console, the rest goes to whoever runs the server.

**Marks**, for the merge requests the person confirmed, in `language`, never mentioning the bot; `coach.py mark DIR --mrs … --text-file FILE`, one call per text:

```
Coach: reviewed 01.12.
- <lesson title> → <the merge request that carries it> (<file>)
No lesson: 3 threads (fixed in code).
```
