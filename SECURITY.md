# Security Policy

## Supported versions

| Version | Status |
| --- | --- |
| 0.9.0-beta.1 | Beta |
| Earlier development versions | Unsupported |

## Responsible use

Only scan publishers and sources that you are authorized to access.

Respect publisher terms, robots.txt, rate limits and access restrictions.
Do not bypass authentication, access challenges or server protections.

## Security controls

Fast News implements bounded network requests, DNS/IP validation,
redirect restrictions, origin checks, resource budgets and cooldowns.

Application-level SSRF protection is not a substitute for network
isolation and restrictive egress policies.

## Data handling

The Brain stores compact source strategies and aggregate observations,
not article bodies or historical article lists.

Do not publish local databases, credentials, private configuration
or full local benchmark reports.

## Reporting vulnerabilities

Contact the project maintainer privately before publicly disclosing
an exploitable vulnerability.

Include the affected version, reproduction steps and impact.
Remove credentials and private information from reports.

No security response SLA is currently provided.
