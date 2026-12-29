plugins {
    id("com.android.application")
}

val twaHost = providers.gradleProperty("twaHost").get()
val appVersion = providers.gradleProperty("appVersion").getOrElse("0.0.1").removePrefix("v")

// 1.2.3 -> 1002003. Android only installs an update whose code is not lower.
val appVersionCode = Regex("""(\d+)\.(\d+)\.(\d+)""").matchEntire(appVersion)
    ?.destructured
    ?.let { (major, minor, patch) ->
        major.toInt() * 1_000_000 + minor.toInt() * 1_000 + patch.toInt()
    }
    ?: throw GradleException("appVersion must look like 1.2.3, got '$appVersion'")

val keystorePath = providers.environmentVariable("ANDROID_KEYSTORE_PATH").orNull

android {
    namespace = "org.sharebubble.app"
    compileSdk = 36

    defaultConfig {
        applicationId = providers.gradleProperty("twaApplicationId").get()
        minSdk = 24
        targetSdk = 36
        versionCode = appVersionCode
        versionName = appVersion

        manifestPlaceholders["twaHost"] = twaHost
        resValue("string", "launch_url", "https://$twaHost/")
        // The app's half of the Digital Asset Links check; the website's half is
        // /.well-known/assetlinks.json.
        resValue(
            "string",
            "asset_statements",
            """[{\"relation\":[\"delegate_permission/common.handle_all_urls\"],""" +
                """\"target\":{\"namespace\":\"web\",\"site\":\"https://$twaHost\"}}]""",
        )
    }

    buildFeatures {
        resValues = true
    }

    signingConfigs {
        if (keystorePath != null) {
            create("release") {
                storeFile = file(keystorePath)
                storePassword = System.getenv("ANDROID_KEYSTORE_PASSWORD")
                keyAlias = System.getenv("ANDROID_KEY_ALIAS")
                // PKCS12 keystores (keytool's default) use one password for both.
                keyPassword = System.getenv("ANDROID_KEYSTORE_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"))
            // Null without a keystore, which leaves the APK unsigned.
            signingConfig = signingConfigs.findByName("release")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("com.google.androidbrowserhelper:androidbrowserhelper:2.8.0")
}
