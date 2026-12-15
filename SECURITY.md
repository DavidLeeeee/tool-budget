# Security policy

tool-budget stops runaway agents: a bug that lets calls run past a configured limit is a security issue.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private reporting instead:
**Security → Report a vulnerability** on this repository.

Include, if you can: the tool-budget version and Python version, the configuration involved, code that
reproduces the problem, and what you expected.

You will get a first answer within 7 days. Fixes are released as a patch version of the latest minor
release, with a GitHub Security Advisory (and a CVE when appropriate). Reporters are credited unless they
ask not to be.

## Supported versions

| Version | Security fixes |
| --- | --- |
| Latest 1.x minor release | Yes |
| Previous 1.x minor release | Yes, for 6 months after the next minor release |
| Older releases (all 0.x: they have known bypasses, listed in the CHANGELOG) | No: upgrade |

- **Python:** every CPython version from 3.11 that has not reached its end of life. Support for a
  Python version ends with the first minor release after its end of life.
- **Deprecation:** before anything in the public API is removed, it raises `DeprecationWarning` for at
  least one minor release and at least three months; it is removed only in a new major version.

## Scope

In scope: a call that is allowed although a limit is used up; a repeat that is not detected; a crash on unusual arguments.

Out of scope (documented limitations): a few calls slipping past a limit when they run at the same moment (usage is counted after each call); usage lost when the process restarts with the in-memory store.
