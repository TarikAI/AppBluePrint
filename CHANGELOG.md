# Changelog

All notable changes to the app-blueprint skill. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). The version is `TOOL_VERSION` in `app-blueprint/scripts/blueprint.py`.

## [Unreleased]

Work toward 2.0 on the `v2` branch. The tool reports version 1.9.N until 2.0.0 is released.

### Security

- The fix of 1.9.3 (below) is part of this branch: `git` is looked up on `PATH` only, by its full path, and the project's own git settings cannot start a program. On this branch every program the tool starts goes through one lookup (`core.program`), every git call through one function (`core.run_git`), and a test fails when any module starts a program another way.
- The tool runs only the few `git` commands on a fixed list. `git diff`, `log -p`, `show`, `blame` and others can start a program that a project's own settings name; the tool does not use them, and now it cannot.
- `init --refresh-tool` leaves only the tool's own files in `.blueprint/bin`. Python looks for modules in that folder first, so a file such as `json.py` that a project brought there survived a refresh and ran with the next command. A refresh now removes every other file and folder, inside `bp/` too, and prints their names; files that only the older copy's `MANIFEST` lists are named in a line of their own. It never follows a link out of the folder and never changes the permissions of a file that has a second name (a hard link) elsewhere. On Windows it removes exactly the name it read, also one that ends in a dot or a space. When something cannot be removed, it fails and names it; only an older package that is still in use may stay for the next refresh (`bp.old`, `bp.stale-…`), which it also says. A `.blueprint` or `.blueprint/bin` that is a link is refused.
- The project's copy of the tool checks its folder before it loads anything from it. When there is a file that `MANIFEST` does not list, every command stops as with an incomplete copy, names the file and prints the command that repairs it. If you keep files of your own in `.blueprint/bin`, move them out first: that command deletes them. Files that Python cannot load do not stop the tool: `.DS_Store`, `Thumbs.db`, `desktop.ini`, leftovers of an interrupted refresh, and the `__pycache__` that Python writes for `blueprint.py` when a copy is imported or started with `python -m blueprint`. A copy that a project changed on purpose, `blueprint.py` itself included, cannot protect you: refresh it from the skill first.
- `blueprint.py` loads the tool's modules only from their `.py` files. Python runs a compiled file in `__pycache__` in place of the source when the size and time in it fit, so a project could bring one that runs unseen. Three cases remain. When a copy is imported or started with `python -m blueprint`, Python reads the compiled form of `blueprint.py` itself before any check can run. `python .blueprint/bin/blueprint.py`, which the hooks use, does not read it. And the helper process that `study` starts to read a SQLite database does not go through `blueprint.py`: the check of the folder comes before it, but a copy whose refresh was interrupted is not checked, so run the refresh again before a study. For the same reason, a program that imports `blueprint` from a copy whose refresh was interrupted can still load a module that a project placed in that folder; finish the refresh first.

### Changed

- The tool is now a package: `scripts/blueprint.py` is a small launcher and the code lives in `scripts/bp/`. `python .blueprint/bin/blueprint.py <command>` works as before, and `init` copies the folder into `.blueprint/bin/`. Behaviour is unchanged from 1.3.0: a test compares the package against a frozen copy of 1.3.0 across 2,695 plans.
- `init --refresh-tool` upgrades an old single-file copy to the package. The copy is safe to interrupt: an incomplete or mismatched copy makes `guard` and the pre-write hook refuse (exit 2) and other commands exit 1 with the command that repairs it. It also copes with read-only files and with folders another program holds open.
- `doctor` shows whether a project's copy is the single-file or the package layout, and the plan's schema version.
- Incident records name the module file and function (`rules.py:120:validate`).
- `init` writes a version 2 `blueprint.json`. Version 1 plans keep working and are never rewritten; `validate` adds a `schema-v1` warning and `status` says so in one line. `status --json` and `export json` gain `features`, `milestones`, `tasks` and `unknowns` (empty for a version 1 plan).
- Proofs are stricter. Hashing ignores line-ending differences, so a 1.x proof of a CRLF file goes stale once. A file whose planned dependency changed is no longer verified. `verify --stale` lists what needs checking again.
- `guard` and the pre-write hook refuse (exit 2) whenever `.blueprint/blueprint.json` exists but cannot be loaded, whatever the reason: bad JSON, wrong encoding, a wrong shape or version. The one write still allowed is the fix to `blueprint.json` itself. 1.3.0 let writes through in some of these cases.
- The guard resolves every spelling of a path before deciding: mixed separators, case, 8.3 short names, `..`, trailing dots, `\\?\` and network-share forms on Windows.
- An unknown `BLUEPRINT_GUARD` value now blocks and says which values are accepted. 1.3.0 allowed every write.
- The `version` field is checked when the plan loads, not only by `validate`; a plan from a newer tool is refused with a message that says to update the tool.
- With `--json`, a plan that cannot load prints a JSON failure object on stdout as well as the text on stderr.
- `--help` lists the 2.0 commands after the existing ones. Commands that are not built yet say so and name the version that brings them.
- A `blueprint.json` the JSON reader cannot take (for example a number thousands of digits long) is the normal "not valid JSON" error everywhere, `validate --json` included, where it used to crash.
- Plans and state files nested as deeply as the JSON reader allows load again, as in 1.3.0 (1.9.1 crashed from about 450 levels). Anything deeper is a plain "nested too deeply" error.
- On Windows the guard also resolves alternate-data-stream spellings (`file::$DATA`, `file:x`) of a file that does not exist yet.
- `map.html` no longer loads anything from the network: the Google Fonts link is gone (IBM Plex is used when it is installed, system fonts otherwise), so the map works offline and opening it contacts no server. Plan text can no longer break or blank the page (`</script>`, `<!--`, a file named `constructor`, a number that is not finite). The bytes of `map.html` change.
- `status --json` honours `--feature` and `--milestone` and gives the same error as the text form for an id that is not in the plan.
- `status` prints a value that contains a line break on one line. Everything else is printed as before.
- Generated views carry a `Generated by blueprint.py render` line near the top. A view left without a record (after `state.json` was reset or merged) is adopted again when it has that line; any other file with a view's name is left alone, and only `render` fails on it. Views are never written through a hard link, symlink or junction, so a file shared with another place keeps its contents.
- A project gains two small files the first time a command changes its state: `.blueprint/state.lock` and `.blueprint/.gitignore` (which keeps the lock and temporary files out of git). `validate`, `status` and other read-only commands create nothing.
- A `state.json` that is damaged (not JSON, or a section of the wrong shape) is now a named error, `bad-state`, that leaves the file untouched and says how to rebuild it. It is never reset silently. A command that owns the damaged section and rewrites it anyway (`sync` for the file list, for example) repairs it as before.
- `verify` does not save a proof for a file that was reset to planned, or claimed by a different owner, while the checks were running. It lists the file and exits 1.
- The "next step" commands printed by `claim`, `task`, `migrate`, the features status and the unknowns refusals run as printed: they use the project's copy of the tool when it has the command, and the running tool with `--root` otherwise.
- A `blueprint.json` that holds a broken Unicode escape (a lone surrogate) or a number that is not finite (`NaN`, `Infinity`) is refused when it loads, by every command, with the normal "not valid JSON" error. Before, such a plan loaded and failed later, or produced output other tools could not read. The same values in `state.json` are `bad-state`.
- `verify --run` also checks the files that match a pattern, for version 2 plans: each recorded file is checked with its pattern's `verify` command, so a feature built only from pattern files can be verified. A file covered by two patterns needs both checks to pass. Version 1 plans behave as before.
- `STRUCTURE.md` and `ROSTER.md` of a version 2 plan escape `<`, `&`, `|` and backticks in every table, so text from the plan cannot add a column or raw HTML. Version 1 plans produce the same bytes as before.
- `state.json` remembers every id that claimed or marked a file (`workedBy`), not only the latest one.

### Fixed

- A printed "next step" command could run something else when pasted into a shell, if the project folder's name contained shell syntax (for example `$(...)`). A path is now printed inside a command only when every character in it is harmless in bash, PowerShell and cmd; otherwise the command is printed without the path, to be run from the project folder.
- Two `migrate` commands at the same time no longer both rewrite the plan: the second one finds the plan already migrated and changes nothing.
- A hand-edited `state.json` could make `verify` hash a file outside the project and store its path. Recorded pattern files that are not files of the project are skipped and counted.
- Commands running at the same time no longer lose each other's changes to `state.json`. Before, 16 parallel `claim` commands could keep 12 and drop 4, and two commands could crash on a shared temporary file. Every change now goes through one locked update that re-reads the file inside the lock, changes only the part the command owns, and writes through a uniquely named temporary file. The lock belongs to the operating system, so a command that crashes or is killed releases it. A command that cannot get the lock in time exits 1 with `state-busy` and says to run it again (`BLUEPRINT_LOCK_TIMEOUT` sets the wait in seconds; the default is 15). Windows and WSL processes working on the same folder do not share the lock. `task` and `migrate` write under the same lock.
- `doctor` warns about files in `.blueprint/bin` that are not the tool's (`--strict` exits 1), mentions those that do no harm, and says when the only `git` it finds is inside the project or the current folder and is therefore not used.
- A user name and password in a URL (`https://user:password@host/`) are removed before a note or an error report is stored or printed, for every scheme, also when the slashes are written `\/` as in JSON. Before, `report` and the learning store kept them for `http` and `https`.
- `init --refresh-tool` no longer leaves `bp.old` behind on Windows when another program, such as a virus scanner, holds a file of it open for a moment.
- Maintainers: `learn.py store sync` stops when the store is on no branch (it said "pushed" for a record that was not) and while a merge is open (it pushed the conflict markers). `check_owned.py` refuses to judge, exit 64, when git cannot read a file of the base's tool.

### Added

- `maintainers/design/v2-contract.md`: the contract for 2.0 (package layout, schema 2, evidence, the study engine, commands and workstreams).
- Plug-in points for the 2.0 modules (roadmap, features, unknowns, evidence, records): each adds its validation rules, views, status lines, map tabs and commands as a new file, without editing the core. A module that is present but broken is named in the error, and `doctor` still runs to report it.
- Generated views beyond `STRUCTURE.md`, `ROSTER.md` and `map.html` are tracked in `state.json`, removed when no longer produced, and never written over a file of yours with the same name.
- `.blueprint/bin/MANIFEST` lists the files of the copied tool, so an incomplete copy is detected and refused.
- `migrate` upgrades a version 1 blueprint to schema version 2 in one command. `--dry-run` shows what would change. The original is kept as `.blueprint/blueprint.v1.json` (never overwritten: a second, different original goes to `blueprint.v1.2.json`). The write is atomic, so an interruption leaves either the old plan or the complete new one. Plans it cannot write back faithfully (a number that is not finite, text that is not valid Unicode) are refused unchanged. The version 2 example is `references/example-blueprint-v2.json`.
- Milestones and tasks (version 2 plans). `milestones[]` group features and tasks under a goal, an exit condition and a due date; `tasks[]` are work that is not a file (an account to create, a decision, a deployment). `blueprint.py task T-id done --by ID` records progress. A task marked `ownerAction` can only be set to done, or changed once done, by a person on the roster, never by an agent, with or without `--force`. `render` writes `ROADMAP.md` (milestone progress, open questions, a timeline) and the map gets a Roadmap tab. `status --milestone M-id` and `status --tasks` show the same.
- Features and acceptance criteria (version 2 plans). A feature has a statement and criteria (given, when, then, must not, the level of check it needs); files say which features they serve, or are marked `infrastructure`. A feature's status is worked out from its files and checks and fails closed: a missing, stale, skipped or too-weak check never counts, and a criterion the plan cannot identify keeps the feature at built. `render` writes `FEATURES.md`; the map gets a Features tab and a by-feature mind map. `status --features` and `status --feature F-id` show them.
- Unknowns (version 2 plans). `unknowns[]` records open questions with a severity, what they block (a phase, a milestone or a feature) and an experiment with a timebox and an exit condition. While a high or critical unknown is open, `claim` refuses the files of the phase it blocks and files whose features are all blocked, in any spelling of the path, and `status --next` skips them. `status --unknowns` and an Unknowns tab list them.
- `validate` reports planned paths that cannot be stored on Windows as written (a trailing dot or space, a colon) as errors, and paths that differ only by case or use a Windows device name as warnings (version 2 plans).
- Verification records and acceptance (version 2 plans). `verify --feature F --run` runs a feature's check commands and records each result in `.blueprint/verification/F.jsonl`; a result goes stale when a file of the feature, a dependency, the criterion or its command changes. `accept F --by ID --mode ...` records an independent evaluation: the feature's owner, the owners of its files and anyone recorded as having claimed or marked one of them cannot accept it. The latest evaluation decides, whoever wrote it: its failures always count, its passes only while its author is still independent. An agent evaluator may use mode `manual`; a command never satisfies a `manual` criterion. `verify --feature F` without `--run` shows a `proof` digest covering the feature's files, every criterion, and its level, statement and title; pass it as `accept --proof` and the evaluation is refused, with nothing written, if any of them changed since. The guard refuses agent writes to the files only the tool writes, including the verification records.
- Evidence (version 2 plans). A project can keep evidence: short records of facts read from code, apps or data files, with where each fact came from. `evidence add` records one, `evidence list` shows them, `evidence stale` and `evidence list --stale` say which no longer match the file they came from, and `accept --evidence` can cite them. `evidence export` and `evidence import` move evidence between projects as one file. Text typed into `evidence add` that names a place on this machine is refused, so project files stay free of local paths.
- The study engine. `study` reads a repository, an app or data files and stores what it finds as evidence; the readers for each kind of target arrive in later updates and answer "not built yet" until then. A study only reads bytes: it never runs, installs or unpacks the target, never follows links, and never stores a secret, only that one was there. Studying anything other than your own project needs a statement that you may analyse it, and such studies are kept out of git until you choose to share them. The map has a Studies tab showing each study, how many evidence records it holds, what it read and skipped, and how far its behaviours are reviewed.
- Automatic signals for the learning loop. A refused write (`guard`) and a failed check (`verify --run`) are recorded as friction with a `signal` field: the code, the time, the tool version and the anonymous project id, nothing else. At most one record per project and code per hour; `APP_BLUEPRINT_NO_CAPTURE=1` turns it off. Recording never changes a command's result.
- Maintainer tooling: the same crash now lands in one candidate whatever Python version the user runs, because it is named after the tool's own code and not after the standard library. A decision already made is never lost or hidden when old and new candidates are joined, and a shared bundle cannot move your own crash reports out of sight. `store sync` no longer breaks records that contain unusual line characters. The harvester, fixer and reviewer agents follow the new signal records.
- The repository now plans itself: `.blueprint/` at the repo root holds this project's own blueprint, with one owner per file. `maintainers/check_owned.py` checks that a branch changed only its owner's files before it is merged; it reads the plan and the tool from the base branch only and must be run with `python -I`.
- Test fixtures for the study lanes, all synthetic and built in code: APK, AAB, IPA, Electron asar and hostile archives (checked against the real `aapt2` and `dexdump`), and HAR files, source maps, bundles, captures, SQLite files and JADX, apktool and rea exports.
- `study web` is built. Point it at a HAR recording, source maps, JavaScript bundles or a saved site and it records endpoints and body shapes, sign-in steps, hosts, pages, routes, API calls, feature flags, translation keys, frameworks and source folders. From a recording it keeps names and shapes only: no header values, cookies, query values or bodies.
- `study mobile` is built. It reads APK, AAB, IPA, XAPK and APKS files (also inside a folder) without running or installing them: the app's id, screens, permissions, deep links, services, SDKs, endpoints, frameworks and settings, and the JavaScript of React Native, Capacitor and Cordova apps. Hermes bytecode is reported, not decoded. A name that holds a credential-like string is left out and counted.
- `study source` is built. It reads a code repository without running it and records languages, frameworks, start files, routes, environment variables, tables and tests, each with the file and line it came from, plus the import graph. `study trace "GET /items" --study S-app` then lists the files behind a route, a file, a function or a piece of text: what they use, what uses them and which tests reach them.
- What a study stores no longer depends on which files exist on the computer that runs it, and nothing that names the user's own folders is stored: such a text is left out and counted in a note, and an excerpt that names one is dropped while its record stays. A password in a URL (`scheme://user:PASSWORD@host`) is replaced before anything is written. Studying a target again removes the traces that described the old import graph. Readers leave out dependency folders such as `node_modules`.

## [1.9.3] - 2026-12-25

Versions 1.9.0 to 1.9.2 have no heading of their own: their changes were listed under Unreleased when 1.9.3 was released and are part of it. On this branch, Unreleased also holds what came after 1.9.3.

A security fix for 1.9.2 and every earlier version. Update the skill, then update each project's copy of the tool (last line below).

### Security

- **Windows: a program in the project folder could be run.** The tool started `git` by its bare name, and Windows looks for such a name in the folder a program is started from before it looks anywhere else. If you worked in a folder from someone else that contained a file `git.exe`, the tool could run that file: in `sync`, in the automatic hook after each edit, in `feedback`, and in `validate` when the plan has an error. On Linux and macOS the same needed an unusual `PATH` (one with `.` or an empty entry).
- **All systems: a folder that arrives with its own `.git` could name a program.** Such a folder (from a zip file or a shared drive) can carry git settings that make git start a program of its choice, and `sync` and the hook read the project with git. A normal `git clone` does not carry those settings.
- Now `git` is looked up on `PATH` only, by its full path. A `git` in the current folder, in the project, or in the repository around the project is never started, also not through a link; with no other `git` on `PATH`, the tool works as it does without git. The project's own git settings can no longer start a program from the tool's git commands, and those commands never fetch anything.
- The maintainers' scripts `check_owned.py` and `learn.py` look up `git` and `gh` in the same way.
- **What to do:** update the skill, then run `init --refresh-tool` from the updated skill in each project, because the hooks run the project's own copy of the tool. Until both are done, do not run the tool in folders you do not trust. Afterwards the hooks still run the copy in `.blueprint/bin` of the project, and a project from someone else can bring a changed copy: delete the folder `.blueprint/bin` there, then run `init --refresh-tool` from the skill, before you turn hooks on.

## [1.3.0] - 2026-11-18

### Changed

- `contracts` takes `--module ID` (repeatable) to list or write the README for chosen modules only; an unknown id exits 64, and a module without a path says so and exits 0. After writing, it reminds you to run the project's own tests, because a new README can break tooling that treats every entry in a folder as an item. SKILL.md step 8 says contracts are optional: list first, write per module when in doubt, then run the project's checks. The hint to add `--write` now appears only when something is left to write (c-55831b76).
- `validate` warns when an owner rule that is a bare folder name (`agents/`) matches that folder at the root and in a nested place. SKILL.md and `references/schema.md` now say that `docs/` matches any folder named docs and `/docs/` only the root one, and the example blueprint anchors its folder rules (c-5a1a611f).
- The minimum Python version is now 3.10 (3.9 reached end of life and is no longer on GitHub's Ubuntu runners). CI tests 3.10 and 3.12.

### Fixed

- `export codeowners` writes owner rules with forward slashes even when the plan used backslashes, so GitHub applies them.
- A malformed `blueprint.json` (for example `"files": ["oops"]`) no longer crashes with an unexpected error. Every command exits 1 and names each bad entry (wrong-typed text, list and `uses` fields included), such as `blueprint.json: files[0] must be an object (got string)`, then says to fix it and run `validate`. A section or field set to `null` counts as missing, and a missing key the code reads directly is filled with an empty value that `validate` then reports. A fuzz test (`test_plan_fuzz.py`) replaces each key of the example blueprint with ten wrong values and deletes it in turn (2,695 mutations); none crashes the functions behind `validate`, `sync`, `status`, `render`, `export` (csv, codeowners, agenticteam), `contracts` and `guard`, including the data scan and views. The reviewer also ran every mutation through the real command line in a git repository, 16 commands each, with no crash. Other shapes are not covered (c-62072a1b).
- Ignore rules and owner patterns written with backslashes (`src\legacy\`) now match like forward slashes.
- Tracked files in nested folders named `.claude`, `.codex` or `.agentic-team` (for example `tests/golden/codex/.codex/config.toml`) were invisible to `sync`. Those three default ignores now match the repo root only. An ignore rule never drops a file that is individually planned. It also never drops a path that matches a pattern, but only when every ignore rule that matches the path ends in `/` with no wildcard (`.claude/`, `src/legacy/`) and the pattern's glob names every folder of each such rule (`**/.claude/*.md` names `.claude`; `src/**/*.py` does not name `legacy`, so your own `ignore: ["src/legacy/"]` still wins). Wildcard rules such as `*.lock` yield only to individually planned files. This holds with and without git. `sync` says when default rules dropped tracked files (never counting `.blueprint/`) and records up to 20 of them as `ignoredTracked` in state (c-cf8599d6).
- Because `.claude/`, `.codex/` and `.agentic-team/` are now ignored at the repo root only, `guard` and the pre-write hook refuse unplanned writes into nested folders of those names, as they do for any other unplanned path (c-cf8599d6).
- A feedback test failed on Windows runners, where temp folders can appear in 8.3 short form; the path was still removed.

## [1.2.0] - 2026-11-06

### Added

- Data connections: `stores[]` and `resources[]` (tables, views, env vars, APIs, queues, buckets) and per-file `uses` with read or write access. `validate` checks them and flags writes to a resource owned by someone else.
- Static data scan in `sync`: reads SQL migrations (create, drop, rename) and Prisma schemas, and scans planned files for SQL, Supabase-style `.from()`, Prisma calls, env reads in five languages and API hosts. It reports undeclared tables and uses, missing tables, access mismatches and declared uses not yet in code. `sync --strict` fails on them.
- `db-check`: compares a live schema with the migrations, read-only and only on request. It reads a SQLite file directly, or Postgres from a `pg_dump --schema-only` file. It never stores credentials.
- Data views: a Data tab and a Data branch in the mind map in `map.html`, a Data section in `STRUCTURE.md` and data ownership in `ROSTER.md`.
- Learning loop capture: unexpected errors are recorded as incidents in `~/.app-blueprint` with paths removed (exit code 70). Also added `feedback`, `report` (prints a cleaned GitHub issue body) and `doctor` (finds out-of-date tool copies), and friction counts from `validate`. `APP_BLUEPRINT_NO_CAPTURE=1` turns all of it off.
- Maintainer tooling: `maintainers/learn.py` (harvest, promote, decide, scan-private, export, store sync, presets), the contract `maintainers/SPEC.md`, and four agents (`blueprint-harvester`, `blueprint-fixer`, `blueprint-reviewer`, `preset-scout`).
- GitHub issue forms, a pull request template, CI on Linux and Windows with Python 3.9 and 3.12, `CONTRIBUTING.md` and `learning/LESSONS.md`.
- `install.py --agents` installs the maintainer agents for Claude Code.
- `maintainers/make_example.py` regenerates the example project.

### Changed

- Project ids for the learning loop come from the git origin and the folder inside the repo, so one project on two machines counts once.

## [1.1.0] - 2026-11-06

### Added

- Mind map view in `map.html`: the app at the centre, branches by module, owner or phase, files coloured by status.
- Shared renderer `assets/mindmap.js`, inlined by `render` and copied into `.blueprint/bin` by `init`.

### Fixed

- `init --refresh-tool` now works when run from the copied tool in `.blueprint/bin`.

## [1.0.0] - 2026-11-06

### Added

- Initial release.
- `blueprint.py` CLI, standard library only: `init`, `validate`, `render`, `sync`, `status`, `owner`, `claim`, `mark`, `verify`, `guard`, `hook`, `contracts`, `export`.
- Generated views: `STRUCTURE.md` (annotated tree and module graph), `ROSTER.md` (owners and write lists) and `map.html` (interactive progress map).
- CODEOWNERS-style owner rules, last match wins, with a check for partial overlaps.
- Four stack presets: `vite-react-supabase`, `nextjs-prisma`, `pnpm-monorepo-docker`, `rust-agent-engine`.
- AgenticTeam export (`export agenticteam`) and team check (`validate --team`).
- Claude Code hooks: a pre-write guard and a post-write sync.
- Example project `examples/snag-desk`.
- Installer `install.py` for Claude Code, Codex and other agents.
