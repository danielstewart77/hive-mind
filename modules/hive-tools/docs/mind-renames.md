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
mount under the old name. The files the mind reads at start are rewritten to the
new folder, and each conversation is carried to where the new name finds it:
dsh's records are moved and their first line rewritten, Claude's project folder
is renamed to the new folder's name, and codex's first line is rewritten. A
conversation that cannot be carried makes the rename refuse before anything
moves, saying which one and why. An undo carries them back. The broker retargets
its cached routes to the new gateway URL; the old network name is then free.
User skill and soul contents are not searched or replaced.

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
under .dsh, .claude and .codex exist. An undo puts the three back, removes any
file the start under the new name made there, rewrites the new folder's name
back in any file the start changed, and then checks that nothing under those
folders still names the new folder; if one does, the record says which. The
copies are removed when the rename ends, done or undone. Of a failed renamed
container only Docker's state (status, exit code, its error, times) is noted in
the record. Its log is not kept: a mind's output could carry a key.

If recovery is pending, use Retry recovery on the Mind's page. Do not delete
either journal or either container manually: the interrupted phase and exact
original image/configuration are needed to recover safely.
