# The secret scan of every git object

The step "gitleaks dir (every object, in streams)" of the job `gitleaks` in `.github/workflows/ci.yml` scans every object that any ref reaches. `tools/object_streams.py` writes the objects into five files, the streams, and gitleaks scans the folder that holds them. Read this before you change the builder or the gitleaks image. What it says about gitleaks and its default config is about version 8.30.1.

The step runs `bash tools/scan_objects.sh REPO WORK` from the root of the checkout: it makes the folder `WORK` (an absolute path, which docker mounts) for the streams, the log and `report.json`, runs the builder and then gitleaks. It needs what the job sets up: the image in `GITLEAKS_IMAGE` and the config in `$RUNNER_TEMP/gitleaks.toml`. It ends with 0 without a finding and 9 with one. Any other code is a failure of the scan itself, or a name that matches one of the [rules on the path alone](#rules-on-the-path-alone): the builder stops on it before gitleaks runs, and there is no report. With 9, the report names the rule and the stream of each finding, with the secret redacted. [The self-test](#the-self-test) runs the same script first.

The builder takes three arguments, `REPO OUT TOTAL`: the repository, an empty folder for the streams, and a file that gets the number of bytes of all streams.

## Why streams

The default config skips some paths, for example `*.svg`, a file named `gitleaks.toml` at any depth, or anything under `node_modules/`. It also never reads commit, tag or tree objects. So the builder writes what every object holds into streams, and gitleaks scans those.

`objects.txt` holds these records, each after a separator:

- every blob, commit (headers and message) and annotated tag, raw except for the ids described under [Object ids](#object-ids);
- after them every distinct name, in sorted order, each as a record with the header `name`. A tree gives no record of its own.

The names are:

- every entry name of any tree;
- every path that `git rev-list --objects --all` gives, and the tag name that it gives for an annotated tag;
- every complete path of a file, folder or submodule in the tree of each commit and in each tree that an annotated tag points at.

The complete paths are needed because `git rev-list` gives each object one path only, and a credential can run across folder names (base64 holds `/`). When two paths share a blob or a folder, the one that forms the credential may be the path that `git rev-list` does not give.

Each name is a record of its own, so that the separator stops a match from running across names, as it does across objects. Otherwise crafted names could form one match that spans several of them and that the allowlist of a rule then drops, with a real secret in a name in the middle.

The other four streams are described under [Rules bound to a path](#rules-bound-to-a-path).

gitleaks can skip a file it cannot read without logging an error. So the step fails unless gitleaks reports exactly the number of bytes in `TOTAL`.

## Blocks and slices

gitleaks reads a file in chunks of 100000 bytes. When a chunk does not end in two newlines, it reads on to the next blank line, at most 25000 bytes (`sources/file.go` and `sources/common.go` of gitleaks). Each chunk is matched on its own and chunks do not overlap, so a secret across a chunk end is not found.

A stream is therefore a sequence of blocks:

- A block has exactly 100000 bytes (`BLOCK`) and ends in at least two newlines. Every read ends at a block end without reading on, so each block is one chunk.
- A record that does not fit in what is left of a block starts the next block. The rest of the block is filled with newlines.
- A record of up to 98857 bytes of data (`SLICE`) is written whole. So every object up to that size, counted with the dots that break its [object ids](#object-ids), lies whole in one chunk, as a file of that size does in a file scan.
- A longer record is split into slices of 98857 bytes that start every 49428 bytes (`STEP`, half a slice); the last one ends at the end of the record. Each slice is a record of its own, and its header names the object and the offset of the slice.

`SLICE` is what is left of a block after the separator, the longest header (`HEADER`: the longest type, a SHA-256 id broken by a dot, and an offset of up to 20 digits), the two newlines around the data and the two newlines of padding.

A match of up to 49428 bytes thus lies whole in one slice. That is more than three times a 16384-bit RSA private key block.

## The lead block

gitleaks skips a file whose first chunk looks like an `application/*` type, and some of those signatures are plain ASCII text. It checks only until it has read a newline. So each stream starts with a block of 100000 newlines, and nothing after it is checked. A stream without records holds only this lead block, and so do all five when the repository has no objects.

## The separator

A match may start in one record and run into the next. When the allowlist of a rule then drops it, the next record's own match is never tried; the Kubernetes rule, for one, drops any match that holds `\n---\n`. The separator (`SEP`) keeps a match from getting that far. It has three parts.

**1024 newlines.** A bounded window of the default rules spans at most 300 newlines (the Kubernetes rule).

**The barrier line** `"'KEY-----`. Two rules run on, unbounded, to a closing marker or quote: `private-key` to `KEY-----`, and `curl-auth-user` to a quote followed by a space. The barrier line holds the marker, and its quotes are followed by no space, so both matches end inside the separator. The class of the `jwt-base64` rule stops at this line too.

**The line** `---`. Where an unbounded `\s*` or `\s+` can take the newlines, the rule next needs text that this line does not give: a key and a colon, a value, `=>` or `/>`.

## Object ids

gitleaks applies the keywords of a rule to a whole chunk, and a chunk here is a block of many records. Once one record holds a keyword of a rule, the rule runs over every record of the block. One default rule takes a bare string of 40 hex digits, which every SHA-1 object id is.

So the builder never writes a bare object id of its own:

- A record header names its object by the id broken in two by a dot.
- A name record holds only the name: of a `git rev-list` line it gives the path, not the id.
- In the header lines of a raw commit or tag, up to the first empty line, the id of a `tree`, `parent` or `object` line is broken the same way, also in the tag inside a `mergetag` header. This is done only when the builder has listed that id itself.

A real object id is no secret. Any other value is scanned as written, such as an extra `object` header line, which git accepts in a commit. Every other header line, the signatures and the message stay raw.

What is left fails closed. These still give a finding:

- a keyword in one record and a real value of 40 hex digits in another record of the same block, such as the pinned commit of an action;
- the object line of a tag inside a `mergetag` header when that object is not in the repository.

## Rules bound to a path

Four rules of the default config fire only on a path that matches their path regex. Each has a stream of its own (`ROUTES`) that holds only the blobs with a matching name:

| Stream | Rule | Path regex |
|---|---|---|
| `objects.yaml` | `kubernetes-secret-yaml` | `(?i)\.ya?ml$` |
| `objects.tf` | `hashicorp-tf-password` | `(?i)\.(?:tf\|hcl)$` |
| `objects.php` | `freemius-secret-key` | `(?i)\.php$` |
| `nuget.config` | `nuget-config-password` | `(?i)nuget\.config$` |

The builder writes the `$` of Go as `\Z`. It reads the trees for the names that each blob has in any reachable tree, and one matching name is enough. The rule thus sees a blob as gitleaks would see a file at that path: a file under a skipped path, such as `node_modules/app.yaml`, is still covered, and other text is not.

Every rule runs on every stream, so a finding of another rule in such a blob shows up more than once.

## Rules on the path alone

Some rules fire on the path alone. In the default config only `pkcs12-file` does, with `(?i)(?:^|\/)[^\/]+\.p(?:12|fx)$`. No stream has a name that matches such a rule, is on a path allowlist or has an archive extension, so these rules never fire on a stream.

The builder checks them by name instead (`PATH_ONLY`), over every name that a blob has in any reachable tree. Its regex is for the full name of a tree entry; gitleaks matches the whole path, which ends in that name. On a match the step fails, and names the rule but not the file.

## What the scan does not find

- A match longer than 49428 bytes in an object of more than 98857 bytes, when no slice holds all of it.
- In an object of more than 98857 bytes, a match whose keyword is more than half a slice away, when no slice holds both. A file scan misses these only in a file over 100000 bytes, across its own chunk ends.
- A match of a rule that is anchored at the start or end of the text, with no alternative that takes a newline: every record ends in a newline and none starts a chunk. In the default config only `sidekiq-sensitive-url` is such a rule. It ends in `(?:[\/|\#|\?|:]|$)`, so a blob that ends in such a URL without a newline, held only in history or under a skipped path, is not found here. The history scan still sees one outside the skipped paths.
- A credential across the folder names of a tree that a ref points at directly, without an annotated tag, when `git rev-list` gives another path for the object. The builder walks complete paths only from commits and annotated tags.

## The self-test

A scan that finds nothing looks the same as a scan that can find nothing. So the step "gitleaks self-test (planted tokens)" runs before every real scan. `tests/planted_secrets.py` makes a repository with three planted tokens, `tools/scan_objects.sh` scans it, and the step fails unless the scan ends with 9 and the report names each token by rule and by stream:

| Planted | Rule | Stream | Why |
|---|---|---|---|
| a token across the offset 98857 (`SLICE`) of a longer blob | `github-pat` | `objects.txt` | only the overlap of the slices holds it whole |
| a token in a blob that starts with `%PDF-1.7` | `gitlab-pat` | `objects.txt` | gitleaks skips the same bytes as a file of their own |
| a Kubernetes `Secret` in a `*.yaml` under `node_modules/` | `kubernetes-secret-yaml` | `objects.yaml` | the rule needs the path, and a file scan skips that folder |

The tokens are put together at run time, the same in every run, so no scanner finds one in the source.

The self-test does not prove that:

- a rule that is not among the three still works, nor the streams `objects.tf`, `objects.php` and `nuget.config`;
- the lead block is there: all three tokens are found without it too, since a separator then starts each stream.

## After a bump of the gitleaks image

A red self-test after a bump means that the scan is blind in that case, not that the case should go.

Check again, in the source and the default config of the new version:

- the chunk size and the limit of reading on;
- whether keywords still apply per chunk;
- rules with a window that can cross the separator or exceed half a slice;
- rules anchored at the start or end of the text;
- rules that match a bare object id;
- the path regexes of the four rules bound to a path;
- the rules that fire on the path alone.
