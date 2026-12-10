# Style

A lean codebase does the same job in far fewer lines. These practices come from reading `openai/mcpfs`, a dense Rust codebase, against this repo's Python. They apply to new and rewritten code, and `python3 $OC/skills/audit/scripts/cut_measure.py --style <repo>` measures a repo.

## The practices

- **One function holds one whole job.** Keep a job's steps together: past `functionLines` in `$OC/docs/LIMITS.json` a function is reviewed, not split, up to the cap of twice that. A helper with one caller that saves no repeated lines is inlined, and so is a wrapper that only returns another call
- **Comments say only a non-obvious why**, such as the race a lock guards. A public item gets a one-line doc comment that adds to its name. No story numbers in code
- **One error type per boundary, mapped once where it leaves.** Write no handler for a case that cannot happen, so a lock that cannot be poisoned in practice just unwraps
- **Limits are named constants at the top of the module**, such as a TTL, a byte cap or an entry count
- **Tests pin edges**, such as an older fetch that must not roll back an attribute, and never restate the code
- **Few files, each a whole concern.** Merge two files that split one concern, and split one file that holds two

## Dense and loose

The same function, from `skills/audit/scripts/cut_measure.py`, written loose and then as it is kept.

Loose, 20 lines:

```python
def get_comment_lines_of_python_file(source):
    """Get the comment lines of a Python file.

    Takes the source of the file and returns the number of lines
    that are comments or docstrings.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # the file does not parse
        return 0
    total = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if ast.get_docstring(node):
                total = total + node.body[0].end_lineno - node.body[0].lineno + 1
    for line in source.splitlines():
        if line.strip().startswith("#"):
            total = total + 1
    return total
```

Dense, 10 lines, the same behavior:

```python
def comment_lines(source):
    """Comment and docstring line count in one Python file's text: lines starting with # plus the lines of every
    module, class and function docstring; 0 when it does not parse."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0
    doc = sum(n.body[0].end_lineno - n.body[0].lineno + 1 for n in ast.walk(tree)
              if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and ast.get_docstring(n))
    return doc + sum(1 for l in source.splitlines() if l.strip().startswith("#"))
```

The dense one drops the docstring that repeats the name, the comment that repeats the `except` and the running totals that `sum` keeps.
