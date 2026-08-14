plugins {
    id("com.android.application")
    id("com.chaquo.python")
}

android {
    namespace = "com.douyin.downloader"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.douyin.downloader"
        minSdk = 26
        targetSdk = 34
        versionCode = 1
        versionName = "1.0"
        // Chaquopy 要求显式声明 ABI（arm64-v8a 覆盖绝大多数手机）
        ndk {
            abiFilters += listOf("arm64-v8a", "x86_64")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }

    // 调试签名使用项目内密钥库（避免依赖用户目录 ~/.android）
    signingConfigs {
        getByName("debug") {
            storeFile = file("../debug.keystore")
            storePassword = "android"
            keyAlias = "androiddebugkey"
            keyPassword = "android"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

// Chaquopy：嵌入纯标准库的 Python 解析程序（douyin_downloader.py）
chaquopy {
    defaultConfig {
        version = "3.11"
    }
}
