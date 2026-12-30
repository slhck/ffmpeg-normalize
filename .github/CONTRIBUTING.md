# Contributing

I welcome fixes for problems you've run into. I review contributions across several projects, so please help me keep the queue manageable.

## Before you start

- Check existing issues and pull requests for the same problem. Use the issue template that best fits your question or report.
- Each contributor may open **up to two unsolicited pull requests in any seven days**. Count them together across [my PyPI projects](https://pypi.org/user/slhck/) hosted under [slhck](https://github.com/slhck). Urgent regressions and changes I've requested are exempt.
- Ask before running automated bug searches on any of these projects. If you've already found several problems, send one short summary and wait for feedback before working on fixes.

## Using AI

AI assistance is welcome. Explain how you used it in the pull request. Review every change yourself, make sure you understand it, test it, and follow up on review comments. Don't let an agent open issues, submit pull requests, or post comments on your behalf.

## Submitting a pull request

- Fork the repository and keep each commit focused on one change.
- For a bug fix, include a minimal example, the expected and actual behavior, and a regression test in `tests/`.
- Describe how you verified the change. Include the commands you ran and their results.
- For new CLI options, update `README.md` and the shell completions in `completions/`.

See [DEVELOPERS.md](../DEVELOPERS.md) for local development instructions.

I may close unsolicited batches, submissions over the limit, or unreviewed AI-generated changes without a detailed review.
