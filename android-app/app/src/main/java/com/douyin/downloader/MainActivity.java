package com.douyin.downloader;

import android.app.Activity;
import android.app.DownloadManager;
import android.content.Context;
import android.net.Uri;
import android.os.Bundle;
import android.util.Log;
import android.view.Gravity;
import android.webkit.DownloadListener;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.TextView;

import com.chaquo.python.Python;
import com.chaquo.python.PyObject;

import java.io.File;

/**
 * 抖音无水印下载器 —— Android 入口（调试版：屏幕顶部显示运行状态）。
 * 通过 Chaquopy 在应用内运行纯标准库的 Python 解析程序（douyin_downloader.py），
 * 启动内置 Web 服务（127.0.0.1），界面为 WebView 加载的网页。
 */
public class MainActivity extends Activity {

    private static final String TAG = "DouyinApp";
    private TextView status;
    private WebView webView;

    private void setStatus(final String text) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                if (status != null) status.setText(text);
                Log.i(TAG, text);
            }
        });
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // 根布局：WebView 全屏 + 顶部状态条（调试用）
        FrameLayout root = new FrameLayout(this);

        webView = new WebView(this);
        root.addView(webView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));

        status = new TextView(this);
        status.setGravity(Gravity.CENTER);
        status.setTextSize(15);
        status.setBackgroundColor(0xFFFFF3CD);
        root.addView(status, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.WRAP_CONTENT));

        setContentView(root);

        File saveDir = new File(getExternalFilesDir(null), "downloads");
        //noinspection ResultOfMethodCallIgnored
        saveDir.mkdirs();
        final String savePath = saveDir.getAbsolutePath();
        setStatus("初始化中... saveDir=" + savePath);

        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(true);
        webView.setWebViewClient(new WebViewClient() {
            @SuppressWarnings("deprecation")
            @Override
            public void onReceivedError(WebView view, int errorCode,
                                        String description, String failingUrl) {
                setStatus("WebView 错误 " + errorCode + ": " + description + "\n" + failingUrl);
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                // 页面加载成功，隐藏调试状态条
                if (status != null) {
                    status.setVisibility(TextView.GONE);
                }
            }
        });
        webView.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent,
                                        String contentDisposition, String mimetype,
                                        long contentLength) {
                try {
                    DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                    req.setNotificationVisibility(
                            DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                    DownloadManager dm =
                            (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                    if (dm != null) dm.enqueue(req);
                } catch (Exception ignored) {
                }
            }
        });

        // 后台线程启动 Python Web 服务
        new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    Log.i(TAG, "Python.getInstance() ...");
                    Python py = Python.getInstance();
                    Log.i(TAG, "getModule(douyin_server) ...");
                    PyObject module = py.getModule("douyin_server");
                    Log.i(TAG, "callAttr(start, savePath) ...");
                    int port = module.callAttr("start", savePath).toInt();
                    Log.i(TAG, "server port=" + port);
                    final String url = "http://127.0.0.1:" + port + "/";
                    runOnUiThread(new Runnable() {
                        @Override
                        public void run() {
                            setStatus("加载页面 " + url);
                            webView.loadUrl(url);
                        }
                    });
                } catch (final Exception e) {
                    Log.e(TAG, "server start failed", e);
                    runOnUiThread(new Runnable() {
                        @Override
                        public void run() {
                            setStatus("启动失败:\n" + e);
                        }
                    });
                }
            }
        }).start();
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
