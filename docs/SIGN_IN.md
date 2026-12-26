# Setting up sign-in

The online version uses an outside service to check who people are, so DedupeLens never handles passwords. These steps are for [Kinde](https://kinde.com). Any service that supports OpenID Connect with a client secret and RS256 should work.

## 1. Create an application in Kinde

1. Create a Kinde account, then choose **Add new application**.
2. Name it `DedupeLens` and choose **Back-end web**, then **Other back end**.
3. Open **View details** and add these addresses, exactly as written:

   | Field | Address |
   |---|---|
   | Allowed callback URLs | `http://127.0.0.1:8400/sign-in/callback` |
   | Allowed logout redirect URLs | `http://127.0.0.1:8400` |

4. Save, and keep the page open. You need its **Domain**, **Client ID** and **Client secret**.

## 2. Choose how people sign in

In **Settings > Authentication**, turn on both of these for DedupeLens:

- **Passwordless > Email + code**
- **Google**

For testing, Google works with Kinde's own credentials. Before the site is public, create your own Google credentials and paste them there, as Kinde asks.

## 3. Connect DedupeLens

```text
dedupelens set-up-sign-in
dedupelens online
```

The first command asks for the three values, checks with the service that they work, and saves them in `.dedupelens/sign-in.json` in your user folder. **Never share that file or the client secret, and never put them in Git.**

On a server, set these instead:

```text
DEDUPELENS_SIGN_IN_ISSUER
DEDUPELENS_SIGN_IN_CLIENT_ID
DEDUPELENS_SIGN_IN_CLIENT_SECRET
```

## Trying it without an account

Tests use a stand-in service, which you can also run by hand. In one terminal:

```text
python tests/fake_sign_in.py
```

In a second one, set the three values above to `http://127.0.0.1:8412`, `test-app` and `test-secret`, then run `dedupelens online`.
