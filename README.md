# relstorage-aws-identity

[![Release](https://img.shields.io/github/v/release/mamico/relstorage-aws-identity)](https://img.shields.io/github/v/release/mamico/relstorage-aws-identity)
[![Build status](https://img.shields.io/github/actions/workflow/status/mamico/relstorage-aws-identity/main.yml?branch=main)](https://github.com/mamico/relstorage-aws-identity/actions/workflows/main.yml?query=branch%3Amain)
[![codecov](https://codecov.io/gh/mamico/relstorage-aws-identity/branch/main/graph/badge.svg)](https://codecov.io/gh/mamico/relstorage-aws-identity)
[![Commit activity](https://img.shields.io/github/commit-activity/m/mamico/relstorage-aws-identity)](https://img.shields.io/github/commit-activity/m/mamico/relstorage-aws-identity)
[![License](https://img.shields.io/github/license/mamico/relstorage-aws-identity)](https://img.shields.io/github/license/mamico/relstorage-aws-identity)

**IAM-based, passwordless authentication for [RelStorage](https://relstorage.readthedocs.io/) on Amazon Aurora PostgreSQL / RDS.**

- **Github repository**: <https://github.com/mamico/relstorage-aws-identity/>
- **Documentation**: <https://mamico.github.io/relstorage-aws-identity/>

---

## Why this package?

Zope/Plone applications that use ZODB with RelStorage typically store a PostgreSQL password in plain text inside `zope.conf`.  On AWS this creates a *secret management problem*: the credential must be rotated manually, stored securely, and is permanently valid if leaked.

`relstorage-aws-identity` solves this by replacing static passwords with **short-lived AWS IAM RDS authentication tokens**:

- Tokens are valid for **15 minutes only**.  A leaked credential becomes useless almost immediately.
- Access is **bound to an IAM identity** (EC2 instance profile, ECS task role, EKS service account, …).  No password ever leaves the AWS control plane.
- Every database login is recorded in **AWS CloudTrail**, giving a clear audit trail of which IAM entity connected and when.
- You can attach `aws:SourceIp` conditions to the IAM policy to restrict access to specific, verified source IP ranges.
- Works with **RDS Proxy**, enabling efficient connection pooling while keeping the IAM security model intact.

> *"Even if an application server is compromised, the database credentials are useless after 15 minutes, and access is strictly limited to authorized AWS identities and specific network ranges."*

---

## How it works

The package registers a custom RelStorage PostgreSQL driver named **`psycopg2+iam`**.  When RelStorage opens a database connection the driver:

1. Parses the host, port, and username from the existing DSN (no changes to your connection string needed).
2. Calls the AWS RDS API via `boto3` to generate a signed authentication token.
3. Injects the token as the `password` field and enforces `sslmode=require` (mandatory for IAM DB auth).
4. Delegates to the standard `psycopg2` driver to open the TLS-encrypted connection.

Tokens are **cached** for a configurable duration (default: 840 s / 14 min) so the AWS API is not called on every connection attempt.

---

## Requirements

| Requirement | Notes |
|---|---|
| Python | 3.10 or later |
| RelStorage | 4.0 or later |
| psycopg2 | 2.9 or later |
| boto3 | 1.20 or later |
| AWS | IAM authentication enabled on Aurora PostgreSQL or RDS PostgreSQL |

The application must run under an **IAM identity** (instance profile, task role, etc.) that has been granted the `rds-db:connect` permission for the target database user.

---

## Installation

```bash
pip install relstorage-aws-identity[psycopg2]
```

Or with [uv](https://github.com/astral-sh/uv):

```bash
uv add "relstorage-aws-identity[psycopg2]"
```

---

## AWS setup

### 1. Enable IAM authentication on the database

```bash
aws rds modify-db-cluster \
    --db-cluster-identifier my-aurora-cluster \
    --enable-iam-database-authentication \
    --apply-immediately
```

### 2. Create a database user mapped to IAM

```sql
CREATE USER mydbuser;
GRANT rds_iam TO mydbuser;
```

### 3. Grant `rds-db:connect` to the IAM role

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "rds-db:connect",
      "Resource": "arn:aws:rds-db:eu-west-1:123456789012:dbuser:cluster-ABCDEFGHIJKL/mydbuser"
    }
  ]
}
```

Attach this policy to the IAM role assumed by your EC2 instance, ECS task, or EKS service account.

---

## Configuration

### zope.conf (Zope / Plone)

```xml
%import relstorage_aws_identity

<zodb>
  <relstorage>
    driver psycopg2+iam

    <postgresql>
      dsn host=my-cluster.cluster-xyz.eu-west-1.rds.amazonaws.com
          port=5432 dbname=mydb user=mydbuser
    </postgresql>
  </relstorage>
</zodb>
```

The `%import relstorage_aws_identity` directive loads the package and registers the `psycopg2+iam` driver before RelStorage reads the `driver` key.

### Standalone Python

If you configure RelStorage programmatically, import the package before creating the adapter so the driver is registered:

```python
import relstorage_aws_identity  # registers psycopg2+iam driver

from relstorage.adapters.postgresql import PostgreSQLAdapter
from relstorage.options import Options

options = Options(driver="psycopg2+iam")
adapter = PostgreSQLAdapter(
    dsn="host=my-cluster.cluster-xyz.eu-west-1.rds.amazonaws.com "
        "port=5432 dbname=mydb user=mydbuser",
    options=options,
)
```

### Token cache TTL

By default tokens are cached for **840 seconds** (14 minutes).  Override this with the `RS_IAM_TOKEN_CACHE_TTL` environment variable:

```bash
# Cache tokens for 10 minutes
export RS_IAM_TOKEN_CACHE_TTL=600
```

Set this lower if you need more frequent rotation; set it higher (up to 899 s) to reduce AWS API calls.  The IAM token itself expires after 900 seconds regardless of this setting.

### AWS region

`boto3` resolves the AWS region automatically from the standard sources:

- `AWS_DEFAULT_REGION` / `AWS_REGION` environment variables
- EC2/ECS instance metadata
- `~/.aws/config`

No explicit region configuration is required when running on AWS infrastructure.

---

## Security notes

- **SSL is mandatory.** IAM DB authentication requires an encrypted connection.  The driver adds `sslmode=require` to the DSN automatically if it is not already present.  You may strengthen this to `sslmode=verify-full` by including it explicitly in your DSN.
- **No passwords in config files.** The DSN intentionally contains no `password` field.  The token is injected at runtime and never persisted.
- **Least-privilege IAM policy.** Restrict the `rds-db:connect` resource ARN to the specific cluster and database user.  Use `aws:SourceIp` conditions to limit access to known application subnets.

---

## Target environments

- **Database**: Amazon Aurora PostgreSQL or RDS PostgreSQL (IAM authentication enabled)
- **Application**: Zope / Plone or any Python application using ZODB with RelStorage
- **Infrastructure**: AWS — EC2, ECS, EKS, App Runner, or any environment with an attached IAM role

---

## Development

```bash
# Install dependencies and dev tools
make install

# Run tests
uv run pytest

# Run linter
uv run ruff check src tests
```

---

## Releasing a new version

- Create an API Token on [PyPI](https://pypi.org/).
- Add the API Token to your project secrets with the name `PYPI_TOKEN` at [this page](https://github.com/mamico/relstorage-aws-identity/settings/secrets/actions/new).
- Create a [new release](https://github.com/mamico/relstorage-aws-identity/releases/new) on GitHub with a tag in the form `*.*.*`.

---

Repository initiated with [osprey-oss/cookiecutter-uv](https://github.com/osprey-oss/cookiecutter-uv).
