@echo off
setlocal
rem ============================================================
rem Douyin Downloader - Android APK build script (Windows)
rem Requirements: Android SDK (see local.properties), Gradle 8.5, JDK 17
rem Output: app\build\outputs\apk\debug\app-debug.apk
rem ============================================================

rem 1. Sync the latest main program into the Android project
copy /Y "%~dp0..\douyin_downloader.py" "%~dp0app\src\main\python\douyin_downloader.py" >nul

rem 2. Generate the debug keystore if missing (not committed to the repo)
if not exist "%~dp0debug.keystore" (
    echo [build] generating debug keystore ...
    if defined JAVA_HOME (
        "%JAVA_HOME%\bin\keytool.exe" -genkeypair -v -keystore "%~dp0debug.keystore" -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 -storepass android -keypass android -dname "CN=Android Debug,O=Android,C=US" >nul
    ) else (
        keytool -genkeypair -v -keystore "%~dp0debug.keystore" -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 -storepass android -keypass android -dname "CN=Android Debug,O=Android,C=US" >nul
    )
)

rem 3. Locate Gradle (override GRADLE_HOME to use another install)
if not defined GRADLE_HOME set "GRADLE_HOME=C:\vscodeproject\gradle-install\gradle-8.5"
if not defined GRADLE_USER_HOME set "GRADLE_USER_HOME=C:\dsharness\.gradle-home"

rem 4. Build debug APK
call "%GRADLE_HOME%\bin\gradle.bat" -p "%~dp0." :app:assembleDebug %*
endlocal
