# Android app (APK)

`android/` is a small wrapper that lets people install Bubble on Android from a
downloaded APK, without the Play Store. It is a
[Trusted Web Activity](https://developer.chrome.com/docs/android/trusted-web-activity):
it opens the website full screen in the phone's own browser, so login, camera and
push notifications work as they do there. It contains no app code of its own, and
website changes reach users without a new APK.

It currently opens `share.treibhausdonaufeld.at`, set in
`android/gradle.properties`. An APK works for exactly one domain.

## One-time setup

1. **Create the signing key**, on your own computer:

   ```bash
   keytool -genkeypair -v -storetype PKCS12 -keystore bubble-release.p12 \
     -alias bubble -keyalg RSA -keysize 4096 -validity 10000
   ```

   Back up the file and its password somewhere safe. Android only accepts updates
   signed with the same key: if it is lost, everyone has to uninstall and
   reinstall. Never commit it.

2. **Add the GitHub Actions secrets** (repository settings → Secrets and
   variables → Actions):

   | Secret                      | Value                                              |
   | --------------------------- | -------------------------------------------------- |
   | `ANDROID_KEYSTORE_BASE64`   | `base64 < bubble-release.p12 \| tr -d '\n'` output |
   | `ANDROID_KEYSTORE_PASSWORD` | the password you chose                             |
   | `ANDROID_KEY_ALIAS`         | `bubble`                                           |

3. **Tell the website about the key.** Print the fingerprint:

   ```bash
   keytool -list -v -keystore bubble-release.p12 -alias bubble | grep SHA256:
   ```

   Then configure the deployment behind `share.treibhausdonaufeld.at`:

   | Helm value                    | Compose variable      | Value                                                                       |
   | ----------------------------- | --------------------- | --------------------------------------------------------------------------- |
   | `frontend.android.certSha256` | `ANDROID_CERT_SHA256` | the fingerprint, `AA:BB:…`                                                  |
   | `frontend.android.apkUrl`     | `ANDROID_APK_URL`     | `https://github.com/sharebubble/bubble/releases/latest/download/bubble.apk` |

   `https://share.treibhausdonaufeld.at/.well-known/assetlinks.json` must then
   return JSON with that fingerprint. While it does not, the app still works but
   shows a browser address bar.

   Set the APK link only once a release has the APK attached.

4. **Register with Google** as a developer, with the package name
   `org.sharebubble.app` and this key. Google is rolling out developer
   verification, after which phones make installing unregistered apps much more
   cumbersome. This does not involve publishing on the Play Store.

## Releasing

Every release attaches `bubble.apk` automatically. To add one to an existing
release, run the **Android app** workflow by hand with its tag. Without the
secrets the workflow skips the APK with a warning.

Users only need a new APK when `android/` itself changes (icon, name, domain).

## Building locally

Needs JDK 17+ and the Android SDK:

```bash
cd android
./gradlew assembleDebug
```

For another Bubble instance, add
`-PtwaHost=bubble.example.org -PtwaApplicationId=org.example.bubble`, and set
`ANDROID_PACKAGE_NAME` (`frontend.android.packageName`) on that deployment to match.
