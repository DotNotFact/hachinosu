"""Canonicalize a skill description for the manifest linter."""
def normalize(s):
    return ' '.join(s.split())
