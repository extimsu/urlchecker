# Contributing

Contributions are welcome, and they are greatly appreciated! Every little bit helps, and credit will always be given.

You can contribute in many ways:

## Types of Contributions

### Report Bugs

Report bugs at https://github.com/extimsu/urlchecker/issues.

If you are reporting a bug, please include:

* Your operating system name and version.
* Any details about your local setup that might be helpful in troubleshooting.
* Detailed steps to reproduce the bug.

### Fix Bugs

Look through the GitHub issues for bugs. Anything tagged with "bug"
is open to whoever wants to implement it.

### Implement Features

Look through the GitHub issues for features. Anything tagged with "feature"
is open to whoever wants to implement it.

### Write Documentation

urlchecker could always use more documentation, whether as part of the
official urlchecker docs, in docstrings, or even on the web in blog posts,
articles, and such.

### Submit Feedback

The best way to send feedback is to file an issue at https://github.com/extimsu/urlchecker/issues.

If you are proposing a feature:

* Explain in detail how it would work.
* Keep the scope as narrow as possible, to make it easier to implement.
* Remember that this is a volunteer-driven project, and that contributions
  are welcome :)

## Get Started!

Ready to contribute? Here's how to set up `urlchecker` for local development.

1. Fork the `urlchecker` repo on GitHub.
2. Clone your fork locally::
```bash
    $ git clone git@github.com:your_name_here/urlchecker.git
```
3. Create a branch for local development::
```bash
    $ git checkout -b name-of-your-bugfix-or-feature
```
   Now you can make your changes locally. [docs/architecture.md](docs/architecture.md)
   explains how the program works and what each source file does.

4. When you're done making changes, check that your changes pass the tests::
```bash
    $ hack/install-blood.sh ~/blood && export PATH=~/blood:$PATH
    $ make test   # unit tests
    $ make e2e    # the binary against local servers; use sudo on Linux for ICMP
    $ make lint
```
5. Optional: build the image locally with `make image`.
6. Commit your changes and push your branch to GitHub::
```bash
    $ git add .
    $ git commit -m "Your detailed description of your changes."
    $ git push origin name-of-your-bugfix-or-feature
```
7. Submit a pull request through the GitHub website.

Pull Request Guidelines
-----------------------

Before you submit a pull request, check that it meets these guidelines:

1. The pull request should include tests.
2. If the pull request changes what users see, update README.md: flags, options,
   metrics and how-to guides. Add new config keys to example-config.yaml.
3. If it changes how the program works inside, update docs/architecture.md and
   its diagrams.

Releasing
---------

Maintainers release by pushing a tag. CI does the rest:

* `vX.Y.Z` runs `.github/workflows/release.yaml`. It builds the
  binaries, archives, checksums and an SBOM, and the multi-arch images
  `ghcr.io/extimsu/urlchecker:X.Y.Z` (also `docker.io/extim/urlchecker` when the
  `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` secrets are set). It signs the
  images and the checksum file with cosign keyless and publishes a GitHub release.
* `chart-vX.Y.Z` publishes the Helm chart; see `.github/workflows/chart.yaml`.

Dependencies
------------

Dependabot covers the GitHub Actions and base images only. Check these by hand:

* The Blood toolchain: `toolchain` in `package.blood` and the checksums in
  `hack/install-blood.sh`, then `blood pkg lock`.
* AWS-LC: the archive URLs and checksums in `package.blood`. Watch
  https://github.com/aws/aws-lc/security/advisories.
