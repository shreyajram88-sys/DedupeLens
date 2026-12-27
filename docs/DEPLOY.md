# Putting DedupeLens online with Google Cloud Run

`Dockerfile.cloud` builds a small image (about 150 MB to store) for hosts that keep files in memory. Set up [sign-in](SIGN_IN.md) first, because a public address is refused without it.

## 1. Settings

In the Google Cloud console, open **Cloud Run**, choose to connect a repository, and pick this one. The build type is **Dockerfile**, at `/Dockerfile.cloud`.

| Setting | Value | Why |
|---|---|---|
| Authentication | Allow public access | DedupeLens does its own sign-in |
| Billing | Instance-based | Checks go on after a request has been answered |
| Minimum instances | 0 | It costs nothing while nobody is using it |
| Maximum instances | **1** | Files and sign-ins are kept in the memory of one instance |
| Memory and CPU | 2 GiB, 1 CPU | Must match `--memory 2048` in `Dockerfile.cloud` |
| Execution environment | Second generation | Allows the memory limit for each check |

## 2. Variables and secrets

| Name | Value |
|---|---|
| `DEDUPELENS_DOMAIN` | The address Cloud Run gives the service, such as `dedupelens-123456.us-central1.run.app` |
| `DEDUPELENS_SIGN_IN_ISSUER` | The sign-in service's domain |
| `DEDUPELENS_SIGN_IN_CLIENT_ID` | The client ID |
| `DEDUPELENS_SIGN_IN_CLIENT_SECRET` | The client secret. Add it as a **secret**, not as a plain variable. |

## 3. After the first deploy

1. In the sign-in service, add `https://ADDRESS/sign-in/callback` as a callback and `https://ADDRESS` as a logout address.
2. In **Billing > Budgets & alerts**, make a budget for Cloud Run with **Spend cap enforcement**. An ordinary alert only sends an email.
3. In **Artifact Registry**, add a cleanup policy that keeps only the newest versions, so old images do not use up the free storage.
4. Check that the limits for each address cannot be avoided by sending a made-up `X-Forwarded-For` header.

## What to expect

- Uploads are limited to 30 MB at a time, because Cloud Run refuses requests over 32 MB.
- After about 15 minutes without visitors, the app stops. Uploaded files are deleted and everyone is signed out.
- PNG photos of about 88 megapixels are too large to open. Large JPEGs are fine, because they can be opened at a smaller size.
