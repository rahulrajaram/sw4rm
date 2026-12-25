# Instructions for agents working on SW4RM

Read [CHARTER.md](CHARTER.md) first. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup
and the tests.

## Fix what SW4RM promises; do not extend it

1. Before you change behaviour, find the text that calls for it: the specification, a
   proto comment, or the documentation of that feature. Quote it in the pull request.
   Text that you added yourself does not count.
2. If there is no such text, keep today's behaviour. Write down a proposal for the
   owner, and carry on with other work.
3. If two documents disagree, or the code and the specification do, and the text does
   not settle it, change neither. Add it to the known deviations in
   `documentation/release-status.md`.
4. Do not change `protos/` or the rules in `documentation/protocol/spec.md` without a
   proposal that the owner has accepted. Typing errors, dates, links and arithmetic are
   fine. Never change the specification to match your code.
5. Safety problems, data loss, crashes, hangs and false results are bugs. Fix them. If
   the fix needs a new rule, that part is a proposal.

If you give work to other agents, these rules apply to your instructions too: mark each
instruction with its source, or as a proposal that nobody carries out yet.

Before a pull request, run:

```bash
python scripts/check_protocol_changes.py --base-ref origin/master
```

It finds changed message formats and changed rules. It cannot tell whether a change in
behaviour fits the charter; that is up to you and the reviewer.
