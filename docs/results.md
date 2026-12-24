# Results

What provgrep was measured to do, each number with the command, corpus and commit that reproduce
it. Every timing comes from the same server, with 8 cores and 31 GB of memory.

## The index

`corpus/github.json` (sha256 0e789fbd9b13, made by `provgrep corpus`) pins 10,943 GitHub
repositories, each to a commit:

- the 500 most-starred of each of C, C++, Go, Java, JavaScript, Python, Rust and TypeScript,
  pinned on 2026-10-24;
- every C repository with 1,000 stars or more, and the 300 most-starred with 10 stars or more of
  each of Ada, C3, Common Lisp, D, Erlang, Fortran, GLSL, Haskell, Jai, Julia, Lua, Nim, OCaml,
  Odin, Pascal, Racket, Teal, Vala and Zig, pinned on 2026-10-29.

On 2026-11-28 `provgrep corpus --prune-irrelevant` left out 213 collections (lists of links,
books, interview practice) and 123 repositories with almost no code, the same tiers pinned again
with `--add` took the next 459, and after they were staged `provgrep corpus --prune-shadows` left
out 96 that are mostly a more-starred repository again (forks, and the old names of repositories
GitHub has moved since). The corpus lists each with why, under `left_out`.

`provgrep build`, with the build code of 7c84c6b, made an index of 33,627,912 distinct functions
from 10,942 of them (one is private) in 36 GB: 13 partitions, each one lexical segment. The
numbers below are over that index unless they say otherwise. Its manifest names efe3b31, a merge of
the same build code before #54's last fix, which is in search only.

## Licenses, against Debian's records

`provgrep evaluate licenses` compares the license provgrep gives each code file with the one
Debian's maintainers record in `debian/copyright`. It covers 300 Python source packages with their
upstream on GitHub: 19,588 code files, Debian snapshot 20261024T000000Z, about 630 MB of downloads,
measured with the code of 3f8588e.
Debian's license names are mapped to SPDX ids by a table of provgrep's own, so the two sides do not
share a detector's mistakes, and a name the table does not know leaves its file out.

A permissive filter would show 15,441 of the files. Debian does not record 74 of those as
permissive, and each of the 74 was read by hand: Debian's record is stale for 30 (upstream
relicensed since) and coarse for 44 (the files carry their own notices). provgrep is wrong for
none of them. Files where both sides agree were not read. The audit, with the reasons and sources
for each file: [truth/debian-python-audit.json](../truth/debian-python-audit.json). The filter
leaves out 216 files that Debian records as permissive, 113 of them python-mhctools, whose
manifest asks for the LGPL and CC-BY-4.0 beside Apache-2.0.

Debian's main section takes only free software, so this set cannot say how provgrep does on
source-available code: conditions added to a permissive license (Dify), an `ee/` directory, a
Business Source License. The code of 568f998 called some of it permissive, and the index above was
made with it. The resolver now answers that such terms are unclear, which no permissive filter
passes; how often it still misses them has not been measured.

## Search

`provgrep evaluate search` runs the four suites in `truth/intents/`. Each question comes with the
calls the code of a right answer makes, and a result is a hit when its code makes all of them, so
the suites need no one to grade results by hand. A hit is not proof of the best answer, which is
why the summary lists the hits for reading. "Answerable" counts the questions whose calls some
function in the index makes at all, which tells a miss of the search from a gap in the corpus.

Searched with the code of 7c84c6b, queries embedded by the 4-layer distillation:

| suite | licenses | questions | a hit first | a hit in the top 10 | MRR@10 | answerable |
|---|---|---:|---:|---:|---:|---:|
| APIs: common tasks in 8 languages | any | 89 | 41 | 76 | 0.59 | 89 |
| | permissive | 89 | 43 | 75 | 0.60 | 89 |
| XRender: what a live session needed | any | 19 | 8 | 14 | 0.51 | 18 |
| | permissive | 19 | 4 | 13 | 0.36 | 18 |
| Languages: common tasks in 19 more | any | 40 | 16 | 30 | 0.51 | 40 |
| | permissive | 40 | 14 | 31 | 0.47 | 40 |
| raylib: what a C program does with it | any | 15 | 7 | 11 | 0.53 | 15 |
| | permissive | 15 | 7 | 12 | 0.56 | 15 |

The totals, 140 hits first and 262 in the top 10, against 139 and 263 over the index of the
corpus before it was pruned (4da3293d763e, the same code). Of the repositories the pruning left out,
three had held a first hit (`py-image-resize` twice, `ocaml-read-lines`).

Over that earlier index, without the order by meaning (without its `dense.json`), a hit came first
for 31 and 26 of the API questions (MRR 0.48 and 0.46) and for 10 and 8 of the languages ones, and
was in the top 10 for 14 and 8 of the XRender ones.

The XRender questions are the 19 that came up while [Tsoding](https://github.com/tsoding) wrote an
XRender program in C from scratch, live ([Tsoding Daily](https://www.youtube.com/watch?v=auzZCp45dJc)),
each with the minute it came up. Most of them are answered by C repositories with 1,000 stars or
more: wine, vcxsrv, compton, chadwm and uTox make calls that none of the 500 most-starred C
repositories make. The index answers 18 of the 19 (16 before those repositories were added).
Nothing in it puts a shared memory image on a pixmap and composites it. Some first hits are
vcxsrv's copy of libXrender, which is the call itself rather than code that makes it, and the
grading cannot tell the two apart. The first steps of any X11 program (XSelectInput, XStoreName
with XMapWindow) are in 57 to 169 functions each, and none of them reaches the top 10: X11 window
code that does something else comes first.

The languages suite asks 40 common tasks, each in one of the 19 languages (a gen_server in Erlang,
a counter in Haskell's State monad, a raylib window in Odin). The raylib suite asks what Tsoding's
musializer and panim do with raylib in C, and each question names raylib: its calls are in 3 to
242 functions each (the suite's coverage), and SDL, GLFW and OpenGL code also makes windows,
textures and sounds.

The index of the 500 most-starred repositories of the 8 languages alone (21,259,913 functions,
corpus sha256 526db429d94b, built at 378bb39, searched with the code of 21c6088) had 41/76/0.59 and
42/77/0.60 on the APIs, and 3/9/0.28 and 3/8/0.24 on XRender (a hit first, a hit in the top 10 and
MRR@10, with any license and with permissive ones).

## Speed

`provgrep evaluate search`, the four suites run a second time in the same cgroup, takes 15.1 ms a
search at the median and 31.9 ms at the 95th percentile with the process and its page cache held
to 2 GB, and 16.0 and 30.3 ms with no limit. It asks each question twice, with any license and with
permissive ones, and the second time the question's embedding is remembered. The order by meaning
costs little because the question is embedded by a small model, while the 13 partitions are
searched on the same 8 cores.

## The same code under different licenses

`provgrep copies` counts the functions whose copies disagree on the license. Of the 33.6 million,
3,477,759 appear in more than one repository, and 178,729 of those are under a permissive license
in one place and a copyleft one in another. Most are short helpers that many projects share, but
23,125 are 40 lines or longer and identical apart from whitespace: vendored copies, forks that
relicensed, code moved between projects.

One of them: the same 34 lines of `ConcurrentHashMap.clear` are detected as Apache-2.0 in IntelliJ
IDEA, and as GPL-2.0 with the Classpath exception and CC0-1.0 in OpenJDK and in j2objc, which took
them from OpenJDK. All three files say that Doug Lea released the code to the public domain. In
IntelliJ's copy that comment comes after the `package` line, where provgrep does not read it yet.
A license taken from a repository says nothing about which of these a function is, and provgrep
does not yet say which copy came first.

## What it takes to serve

The index is larger than the server's memory, and the server has other work to do, so serving was
measured for memory and CPU as well as speed. Four changes cut what it takes, each measured against
main at bf7cd5f with that change alone:

- Reading the index a page at a time (#38). tantivy, numpy and the code blocks map the index's
  files, and Linux reads 128 KB around each page a search faults in, while a search reads small
  pieces at random: a term's entry, posting lists, 100 rows of vectors, 10 blocks of code. With
  `MADV_RANDOM` on every map, a cold run of the four suites leaves 2.03 GB of the index in the page
  cache instead of 9.46 GB, and its p95 is 0.23 s instead of 0.30. The second run is as fast (p95
  67 ms against 68), and stays as fast with the process held to 2.5 GB (p95 68 ms). Without the
  change, 8 GB already slows it to a p95 of 244 ms.
- Leaving words like `the`, `to` and `for` out of queries (#39). `the` is in 26% of functions'
  docs and 28% of their code, and every candidate was moved along its postings in four fields of
  each partition. Without them, the two suites above take 27.8 ms at the median and 51.9 at the
  95th percentile against 35.8 and 73.1. Over the four suites, rows move by one or two either
  way, and the totals stay at 134 hits first and 259 in the top 10.
- Embedding queries with a 4-layer distillation of the embedding model (#40), published as
  [jina-v2-code-query-4l](https://huggingface.co/jjaroztegi/jina-v2-code-query-4l). On one thread,
  over the 155 distinct questions of the suites, a query costs 18.6 CPU-ms against 59 for the
  model in 8 bits, and with #39 the four suites total 139 hits first and 263 in the top 10. Its card
  says how it was trained; `provgrep distill` makes it again ([docs/build.md](build.md#embeddings)).
- Letting the query encoder's threads sleep between queries (#36). onnxruntime's threads spin
  while they wait for work by default, on the cores the partitions' searches need at that moment.

Together, the four suites' second run went from 32.6 ms at the median and 69.0 at the 95th
percentile (bf7cd5f) to 15.5 and 33.2 (the code of 5904e2f).

A second round cut what the index leaves in memory under a limit. Each change was measured alone
against main at 1223e1b, on a 16-core machine with an NVMe disk, the four suites' second run with
the process held to 1.1 GB, where main took 45.0 ms at the median and 221.7 at the 95th percentile:

- Counting a term's documents once (#54). Telling a rare word from a common one counted it in all
  of each partition's term dictionaries on every search: 56 lookups a word. Kept in an LRU, the
  p95 is 111.4 ms, and 18.2 with no limit against 23.3.
- Advising tantivy's maps before the index reads its first documents (#55): opening the index left
  176 MB of `.store` in the page cache, and now 59 MB.
- One connection to the sources, and each JSON value of them kept once (#56): `sources.sqlite` is
  494 MB instead of 1.9 GB, and the process 37 MB smaller.
- A 1 MB dictionary for the code (#57): 7.2 GB of code for 33.6 million functions, against 7.4 GB
  for 32.5 million.
- One lexical segment a partition (#59). The pruned corpus has fewer copies of each function, and
  13 partitions of 2.6 M functions each filled the writer's heap and were written in two segments,
  whose term dictionaries a search under a limit waits on (p95 170 ms at 1.1 GB). With the most heap
  tantivy allows a thread, each is one again (p95 119 ms). Smaller partitions did it too, but 16
  took 38% more CPU a search than 13.

On the 8-core server, whose disk is a SATA SSD, a limit below what the suites leave in the page
cache (1.8 GB) costs more than on NVMe: at 1.5 GB the second run's p95 is 193 ms, at 1.1 GB 206.
At 2 GB it runs at full speed, which is what the site is given.

Measuring memory this way needs the index's pages out of the page cache first, with no other
process mapping them, then two runs in one cgroup (Linux, cgroup v2), whose `memory.stat` says what
the runs left: `file` is the page cache, `anon` the process's own.

```sh
find index/github -type f -exec python3 -c 'import os, sys
for p in sys.argv[1:]:
    fd = os.open(p, os.O_RDONLY); os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED); os.close(fd)
' {} +
systemd-run --user --wait --pipe --same-dir -E PATH -p MemoryHigh=2G -p MemorySwapMax=0 sh -c '
    provgrep evaluate search; provgrep evaluate search
    grep -E "^(anon|file) " /sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/memory.stat'
```

The load test that drove this work found a bug: searches running at the same time shared a
partition's SQLite statement, and some failed with a 500. Each connection now runs one statement at
a time (#35).
