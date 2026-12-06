# Mind rename host support

Hive starts a rename using the permanent Mind UUID. Hive Tools reserves both
names, then its normal human approval gate authorizes the complete operation.
The website waits for the gateway's per-Mind idle gate before asking Tools to
continue. An attached terminal must be suspended or released first.

Configure HIVE_RENAME_PROJECT_DIR with the host Hive stack directory and apply
docker-compose.mind-renames.yml beside the normal Compose file. Precreate the
updates/mind-renames directory, mode 700, owned by the Tools service UID. Give
that UID write access to the managed minds directory, stack file and env file.
The override grants writes only to those resources, preserving the read-only
mount for the remaining Dev root. Hive and comms need the matching rename
support, and Hive needs hive-data's rename_mind/preflight_mind_rename operations.

Tools retains the stopped original container until the website commits the
registry, credential holders, graph label and provider binding. Startup or lost
responses are reconciled from both journals. The website resumes pending work
and keeps the gateway gate closed until commit or verified recovery. Tools
cannot continue without that durable gate and the operation's existing approval.

The image is retained exactly. No dependencies are restarted, no volumes are
deleted, and no key is issued or rotated. Every mount, variable and working
folder of the container file names the new folder only; there is no second
mount under the old name.

What is rewritten, so that nothing of the mind is left under the old name. The
files the mind reads at start or runs, wherever the folder is written in them,
at the end of a string as well as before a slash: under `.dsh`, `.claude` and
`.codex`, the `hooks` folder of a mind that keeps its hook programs there, the
rendered skill copies under `reference`, `workspace` notes, and `runtime.yaml`.
Every field of a conversation record that a harness reads as a place: dsh's
first line (`cwd`, and the project folder it is filed under); Claude's `cwd`,
`workingDirectory`, `originalCwd`, `projectPath`, `file_path`, `filePath`,
`notebook_path`, `persistedOutputPath`, the paths listed as in context, the
working-folder change record, the project folder under `.claude/projects`, and
the `project` of its typed-line history; codex's `cwd` on each line, the folders
its sandbox policy lists, its thread database (`threads.cwd`, `threads.rollout_path`,
`project_roots.path`), the `cwd` of the items in its thread history, and the saved
byte positions into its record files, which move with the lines. What a person and a
mind said, and what a tool printed, is history and is not altered. A record that cannot be
read, or written back exactly as it is, or a file too large to rewrite, makes the rename
refuse before the mind is stopped or anything moves, saying which and why. A file that is
not text, still names the old folder and is not carried field by field (the harness's own
diagnostic logs) is named on the page of the finished rename.

An undo carries every record back by the same code with the two names the other way
round. The broker retargets its cached routes to the new gateway URL; the old
network name is then free. User skill and soul contents are searched like every
other file under those folders, in the places named above.

The tools image needs `zstandard`. An image built without it answers every rename
route with a plain message saying to rebuild the image, and logs it; it never answers
"not found".

A mind's key folder is held by the console, never by the tools. Before the tools
start the renamed mind, the console records that it is copying and copies the
key (and the inference key, if the mind has one) into a folder under the new
name. Once the rename is committed the console removes the old folder; if the
site stopped before that, the next recovery or the page removes it, and if it
cannot be removed the record names the folder and the page shows that. An undo
removes the copy. An empty folder left under the new name by an earlier failed
try is removed before the next rename is accepted; one with anything in it
refuses the rename and says so.

Before a rename moves anything, the tools keep a copy of the mind's hook file
and its Claude and Codex settings (links are followed) and note which files
under the start folders exist. An undo puts the three back, removes any
file the start under the new name made there, rewrites the new folder's name
back in any file the start changed, and then checks that nothing under those
folders still names the new folder (a string that ends at the name counts); if one does, the record says which. The
copies are removed when the rename ends, done or undone. Of a failed renamed
container only Docker's state (status, exit code, its error, times) is noted in
the record. Its log is not kept: a mind's output could carry a key.

If recovery is pending, use Retry recovery on the Mind's page. Do not delete
either journal or either container manually: the interrupted phase and exact
original image/configuration are needed to recover safely.

## A mind an older rename left half-named

`python -m tools.rename_names --folder <stack folder>/minds/<name> --old <old> --new <name>`, run
as root inside the tools container (`docker exec -u root -w /app hive-tools ...`), which has PyYAML and
zstandard and mounts the minds at the stack's own host path, HIVE_RENAME_PROJECT_DIR (see
docker-compose.mind-renames.yml), so the folder is written with that host path, with the mind
stopped. A folder with no runtime.yaml is refused in plain words, so a wrong path never reports success. It refuses a running mind, and a machine that cannot say (no docker) unless told with
`--confirm-stopped`. It checks everything it could refuse before it writes anything, and every
file it writes keeps the owner and mode it had (the container file is root's; the conversation
files stay the mind's). `--check` changes nothing and says what it would change. Run twice, the
second run changes nothing.
