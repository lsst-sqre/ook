#################
Development guide
#################

This page provides procedures and guidelines for developing and contributing to Ook.

Scope of contributions
======================

Ook is an open source package, meaning that you can contribute to Ook itself, or fork Squarebot for your own purposes.

Since Ook is intended for internal use by Rubin Observatory, community contributions can only be accepted if they align with Rubin Observatory's aims.
For that reason, it's a good idea to propose changes with a new `GitHub issue`_ before investing time in making a pull request.

Ook is developed by the Rubin Observatory SQuaRE team.

.. _GitHub issue: https://github.com/lsst-sqre/ook/issues/new

.. _dev-environment:

Setting up a local development environment
==========================================

Local development requires:

- Python 3.14
- Uv_
- Docker or a compatible container runtime

First, clone the Ook repository:

.. code-block:: sh

   git clone https://github.com/lsst-sqre/ook.git
   cd ook

Ook is a Python project that should be developed within a virtual environment.
Create this virtual environment with UV:

.. code-block:: sh

   uv venv
   source .venv/bin/activate

Then install the development dependencies and pre-commit hooks:

.. code-block:: sh

   make init

.. _pre-commit-hooks:

Pre-commit hooks
================

The pre-commit hooks ensure that files are valid and properly formatted.
prek runs the hooks, and installs them into your clone when you run :command:`make init`.

When these hooks fail, your Git commit will be aborted.
To proceed, stage the new modifications and proceed with your Git commit.

Refer to the :file:`.pre-commit-config.yaml` file for the list of hooks that are run.

To run every hook on every file, as the ``lint`` job of the CI workflow does, run the ``lint`` nox session (see :ref:`dev-run-tests`) or run prek directly:

.. code-block:: sh

   uv run --only-group=lint prek run --all-files

.. _dev-update-deps:

Updating dependencies
=====================

Pinned dependencies live in :file:`uv.lock`, and the hooks are pinned in :file:`.pre-commit-config.yaml`.
To upgrade the locked dependencies and the hooks, run:

.. code-block:: sh

   make update-deps

To upgrade the dependencies and re-sync your local environment in one step, run ``make update`` (which runs ``make update-deps`` followed by ``make init``).

``make update-deps`` updates every package in :file:`uv.lock` and every hook.
It takes the newest release that is at least seven days old.
The packages that Rubin Observatory publishes are exempt from this wait, so the command takes their newest release.
They are listed in the ``UV_COOLDOWN_EXEMPT`` variable in the :file:`Makefile`: documenteer, lsst-felis, lsst-resources, lsst-utils, safir, and safir-logging.
To exempt another package for good, add its name to that variable.
To exempt a package for a short time, see :ref:`dev-update-deps-exempt`.

The command also sets the uv version that the GitHub Actions workflows (``UV_VERSION``) and the :file:`Dockerfile` install (:file:`scripts/update-uv-version.sh`).
It applies the same seven-day wait to uv itself, so these get the uv release that :file:`uv.lock` pins after the command.
Nothing else changes those two, so don't edit them by hand: the workflows and the image build use a new uv release only after a pull request made with ``make update-deps``.

Don't set ``exclude-newer`` under ``[tool.uv]`` in :file:`pyproject.toml` to get the wait.
That setting would also apply to Dependabot's own uv runs and to every ``uv sync``.

The Periodic CI workflow runs ``make update-deps`` before its tests each week, to test Ook with the updated dependencies and hooks.
It therefore tests the releases that are past the seven-day wait, and the newest releases of the exempt packages.
It doesn't commit the result.

.. _dev-update-deps-exempt:

When the wait blocks a release you need
---------------------------------------

``make update-deps`` can't take a release that is less than seven days old unless the package is exempt.
You see that in two ways:

- :file:`pyproject.toml` requires such a release, because you or a Dependabot security update raised a requirement.
  ``make update-deps`` stops with "No solution found", and the Periodic CI workflow fails at that step, until the release is seven days old.
- :file:`uv.lock` holds such a release and :file:`pyproject.toml` doesn't require it, for example after a Dependabot security update of a package that only the lock names.
  ``make update-deps`` moves the package back to an older release.
  To take the newest release of that package once, run ``uv lock --upgrade-package <name>`` after ``make update-deps``.

To keep the release across every ``make update-deps``, exempt the package for now and pin it, in one commit:

1. In the :file:`Makefile`, add a line below the ``UV_COOLDOWN_EXEMPT`` list:

   .. code-block:: make

      # Temporary: example-package 1.2.3 (released 2027-01-05).
      # Remove with its constraint in pyproject.toml after 2027-01-12:
      # https://github.com/lsst-sqre/ook/issues/<number>
      UV_COOLDOWN_EXEMPT += example-package

2. In :file:`pyproject.toml`, add a ``[tool.uv]`` table with the pin:

   .. code-block:: toml

      [tool.uv]
      # Temporary: see UV_COOLDOWN_EXEMPT in the Makefile.
      constraint-dependencies = ["example-package==1.2.3"]

   The pin is needed.
   An exempt package gets its newest release with no wait, so without the pin a later ``make update-deps`` could take a release that is newer than the one you checked.

3. Open an issue to remove both, and link it in the :file:`Makefile` comment.

Then run ``make update-deps``, or ``uv lock`` to change nothing else, and put :file:`uv.lock` in the same commit.
:file:`uv.lock` records the constraint, and the ``uv-lock`` hook fails when the two differ.

When the release is seven days old, delete the ``+=`` line and the ``[tool.uv]`` table, and run ``make update-deps``.

Hook pins
---------

Each hook repository in :file:`.pre-commit-config.yaml` is pinned to a commit, and a comment names the tag of that commit:

.. code-block:: yaml

   rev: 3e8a8703264a2f4a69428a0aa4dcb512790b2c8c  # frozen: v6.0.0

``make update-deps`` runs ``prek autoupdate --freeze --cooldown-days 7``, which moves each hook to its newest tag that is at least seven days old and updates the commit and the comment together.
Don't run ``prek autoupdate`` without ``--freeze``, because it replaces the commits with tags.
The command also passes the tag patterns in the ``PREK_EXCLUDE_TAGS`` variable of the :file:`Makefile` as ``--exclude-tag`` options, so that a hook doesn't move to a pre-release tag such as ``v4.0.0-alpha.8`` or ``10.0.0b4``.
Without those options, ``prek autoupdate`` takes a pre-release when it is the newest tag.
The pin protects against a tag that is moved in the hook repository.
A pinned hook still installs its tool from PyPI.

Dependabot
----------

Dependabot opens a grouped pull request each month for each of:

- the GitHub Actions;
- the Docker base image;
- the dependencies that :file:`pyproject.toml` names, which it updates together with :file:`uv.lock` (the ``uv`` updates);
- the hooks in :file:`.pre-commit-config.yaml`, where it updates the commit and the comment of each pin together (the ``pre-commit`` updates).

Each of these updates waits seven days before it takes a release, like ``make update-deps``.
Dependabot security updates don't wait.

Dependabot doesn't update these:

- A package that is only in :file:`uv.lock`, and not named in :file:`pyproject.toml`.
  It changes with ``make update-deps``, or with a Dependabot security update.
- ``UV_VERSION`` in the workflows and the uv image in the :file:`Dockerfile`.
  A Dependabot pull request can raise the ``uv`` pin in :file:`uv.lock`, or the version of the ``uv-lock`` hook, past the uv version that the workflows and the image build install.
  Nothing compares these versions, and the next ``make update-deps`` updates all of them.

.. _dev-run-tests:

Running tests
=============

To test all components of Ook, run nox_, which tests the library the same way that the GitHub Actions CI workflow does.

.. tab-set::

   .. tab-item:: In venv
      :sync: venv

      .. code-block:: sh

         nox

   .. tab-item:: Without pre-installation
      :sync: uv

      .. code-block:: sh

         uv run --group=nox nox

File linting, type checking, and unit tests are run as separate nox sessions:

.. tab-set::

   .. tab-item:: In venv
      :sync: venv

      .. code-block:: sh

         nox -s lint
         nox -s typing
         nox -s unit

   .. tab-item:: Without pre-installation
      :sync: uv

      .. code-block:: sh

         uv run --group=nox nox -s lint
         uv run --group=nox nox -s typing
         uv run --group=nox nox -s unit

With unit tests, you can run a specific test file or directory:

.. tab-set::

   .. tab-item:: In venv
      :sync: venv

      .. code-block:: sh

         nox -s test -- tests/foo_test.py

   .. tab-item:: Without pre-installation
      :sync: uv

      .. code-block:: sh

         uv run --group=nox nox -s test -- tests/foo_test.py

To see a listing of specific nox sessions, run:

.. tab-set::

   .. tab-item:: In venv
      :sync: venv

      .. code-block:: sh

         nox --list

   .. tab-item:: Without pre-installation
      :sync: uv

      .. code-block:: sh

         uv run --group=nox nox --list


Building documentation
======================

Documentation is built with Sphinx_:

.. _Sphinx: https://www.sphinx-doc.org/en/master/


.. tab-set::

   .. tab-item:: In venv
      :sync: venv

      .. code-block:: sh

         nox -s docs

   .. tab-item:: Without pre-installation
      :sync: uv

      .. code-block:: sh

         uv run --group=nox nox -s docs

The built documentation is located in the :file:`docs/_build/html` directory.

To check the documentation for broken links, run:

.. tab-set::

   .. tab-item:: In venv
      :sync: venv

      .. code-block:: sh

         nox -s docs-linkcheck

   .. tab-item:: Without pre-installation
      :sync: uv

      .. code-block:: sh

         uv run --group=nox nox -s docs-linkcheck

.. _dev-change-log:

Updating the change log
=======================

Ook uses scriv_ to maintain its change log.

When preparing a pull request, run

.. tab-set::

   .. tab-item:: In venv
      :sync: venv

      .. code-block:: sh

         nox -s scriv-create

   .. tab-item:: Without pre-installation
      :sync: uv

      .. code-block:: sh

         uv run --group=nox nox -s scriv-create

This will create a change log fragment in :file:`changelog.d`.
Edit that fragment, removing the sections that do not apply and adding entries for your pull request.

Change log entries use the following sections:

- **Backward-incompatible changes**
- **New features**
- **Bug fixes**
- **Other changes** (for minor, patch-level changes that are not bug fixes, such as logging formatting changes or updates to the documentation)

Do not include a change log entry solely for updating pinned dependencies, without any visible change to Ook's behavior.
Every release is implicitly assumed to update all pinned dependencies.

These entries will eventually be cut and pasted into the release description for the next release, so the Markdown for the change descriptions must be compatible with GitHub's Markdown conventions for the release description.
Specifically:

- Each bullet point should be entirely on one line, even if it contains multiple sentences.
  This is an exception to the normal documentation convention of a newline after each sentence.
  Unfortunately, GitHub interprets those newlines as hard line breaks, so they would result in an ugly release description.
- Avoid using too much complex markup, such as nested bullet lists, since the formatting in the GitHub release description may not be what you expect and manually editing it is tedious.

.. _style-guide:

Style guide
===========

Code
----

- The code style follows :pep:`8`, though in practice lean on Black and ruff to format the code for you. Use :sqr:`072` for for architectural guidance.

- Use :pep:`484` type annotations.
  The ``nox -s typing`` test session, which runs mypy_, ensures that the project's types are consistent.

- Write tests for Pytest_.

.. _style-guide-http-api:

HTTP API
--------

- Name every date-valued field in a request or response body with a ``date_`` prefix.
  Examples across Ook's API are ``date_created``, ``date_checked``, ``date_next_check``, and ``date_fetched``.
  Prefer a specific suffix (``date_next_check``) over a bare ``date``, and do not use an ``_at`` or ``_timestamp`` suffix instead.
  This covers bare calendar dates (:py:class:`datetime.date`) as well as timestamps (:py:class:`datetime.datetime`), since the distinction is one of precision rather than of kind.

- Response headers Ook defines follow the same convention, written as a capitalized segment.
  The intersphinx inventory endpoint, for example, reports the age of its cached copy in ``X-Ook-Inventory-Date-Fetched``.

- The one exception is a field or header that carries a **verbatim HTTP header value** rather than a parsed timestamp.
  Such a field mirrors the wire name instead, and is typed as the string it holds rather than as a :py:class:`~datetime.datetime`.
  The intersphinx domain's ``last_modified`` is the standing example: it holds the upstream ``Last-Modified`` header exactly as received, so that Ook can echo it back in a conditional ``If-Modified-Since`` revalidation.

- Publish every identifier that a request or response body, a path parameter, or a self URL carries as a Crockford Base32 ID from :file:`src/ook/domain/base32id.py`.
  The Pydantic field is typed ``Base32Id`` (or its ``Base32IdNoHyphens`` and ``Base32IdShort`` siblings), which validates the checksummed string on the way in and serializes the stored integer back out.
  The ID is minted by Ook rather than by PostgreSQL, so the column that holds it is declared ``autoincrement=False``.
  See the "Resource ID Format" section of :file:`planning/bibliography-api.md` for why the API publishes Base32 strings rather than integers.

- Mint the ID with ``generate_resource_id`` wherever its order is meaningful, which is the case for resources and for anything else paginated by a keyset cursor over the ID.
  That helper mints a time-ordered ID, so plain integer ordering is creation order.
  Mint it with ``generate_base32_id`` instead for a small registry that is never ordered by ID, such as the linkcheck checks and the intersphinx source registry.

- An autoincrement integer primary key stays internal, and is the right choice for a table whose key never leaves the storage layer.
  Join tables, entities the API addresses by name, and cache rows keyed by their URL are all in that category.

- An identifier that is genuinely a string upstream keeps its own type rather than being re-minted.
  The authors' ``internal_id`` and the linkcheck contribution's GitHub ``run_id`` are the standing examples.

Both conventions are enforced by :file:`tests/api_field_naming_test.py`.
That test introspects every Pydantic model defined under :file:`src/ook/handlers`, resolving ``Annotated[...]`` wrappers, optional unions, and :pep:`695` type aliases, and fails with the offending ``module.Model.field`` when a date-valued field lacks the ``date_`` prefix or an ``id`` or ``*_id`` field is typed as a plain :py:class:`int`.
It is pure introspection, so it needs no database or application fixture and runs in the containers-free ``test-unit`` session.

Documentation
-------------

- Follow the `LSST DM User Documentation Style Guide`_, which is primarily based on the `Google Developer Style Guide`_.

- Document the Python API with numpydoc-formatted docstrings.
  See the `LSST DM Docstring Style Guide`_.

- Follow the `LSST DM ReStructuredTextStyle Guide`_.
  In particular, ensure that prose is written **one-sentence-per-line** for better Git diffs.

.. _`LSST DM User Documentation Style Guide`: https://developer.lsst.io/user-docs/index.html
.. _`Google Developer Style Guide`: https://developers.google.com/style/
.. _`LSST DM Docstring Style Guide`: https://developer.lsst.io/python/style.html
.. _`LSST DM ReStructuredTextStyle Guide`: https://developer.lsst.io/restructuredtext/style.html
