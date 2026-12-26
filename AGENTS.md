# AGENTS.md

## External copyright material

The `static/ext-copyright/` folder is dedicated to content hosted on this
site whose copyright is NOT owned by the site author (e.g. third-party
datasheets). Do not put self-written content there. See
`content/misc/licence.md` for the corresponding licence notice.

## Placeholder cats

When adding a cat picture used as a placeholder in a post, update the
`content/misc/placeholder-cats.md` page accordingly. Note that not all cat
pictures are placeholders (e.g. `hadrien-with-cat.png` is a real photo), so
only list the ones actually used as placeholders.

## Link checking

LinkChecker takes ~50s to run. Do not pipe its output directly to `grep` or other
filters in a single command, as the shell will block until completion. Instead,
redirect output to a log file first, then process the log file. This also saves
time when you need to change the processing command — you can re-run the
grep/sort on the existing log file instead of re-running LinkChecker each time.

```bash
./linkchecker.py > /tmp/linkchecker-output.log
grep "Result" /tmp/linkchecker-output.log | sort | uniq -c | sort -rn
```

To also produce a list of ignored URLs for manual checking:
```bash
./linkchecker.py --ignored /tmp/ignored-urls.log > /tmp/linkchecker-output.log
cat /tmp/ignored-urls.log
```
