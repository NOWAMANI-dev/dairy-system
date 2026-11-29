import glob
import re


def normalize_tag(match):
    tag = re.sub(r'\s+', ' ', match.group(0))
    if re.match(r'^\{%\s*(if|elif)\b', tag):
        tag = re.sub(r'\s*(==|!=|<=|>=|<|>)\s*', r' \1 ', tag)
        tag = re.sub(r'\s+', ' ', tag)
    return tag


count = 0
for f in glob.glob('templates/**/*.html', recursive=True):
    with open(f, encoding='utf-8') as fh:
        original = fh.read()
    if not original.strip():
        print("SKIP EMPTY:", f)
        continue
    fixed = re.sub(
        r'(\{%[\s\S]*?%\}|\{\{[\s\S]*?\}\})',
        normalize_tag,
        original,
    )
    if fixed != original:
        with open(f, 'w', encoding='utf-8') as fh:
            fh.write(fixed)
        count += 1
print("Collapsed tags in", count, "files")
