package org.devhubx.app

import android.annotation.SuppressLint
import android.os.Bundle
import android.webkit.WebView
import android.webkit.WebViewClient
import android.webkit.WebChromeClient
import androidx.appcompat.app.AppCompatActivity
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import kotlin.concurrent.thread

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        webView = WebView(this)
        webView.settings.javaScriptEnabled = true
        webView.settings.domStorageEnabled = true
        webView.settings.mediaPlaybackRequiresUserGesture = false
        webView.settings.allowFileAccess = true
        webView.settings.allowContentAccess = true
        webView.webViewClient = WebViewClient()
        webView.webChromeClient = WebChromeClient()
        setContentView(webView)

        // Start Python Flask backend in background
        if (!Python.isStarted()) {
            Python.start(AndroidPlatform(this))
        }

        thread {
            try {
                val py = Python.getInstance()
                py.getModule("start_server").callAttr("start")
            } catch (e: Exception) {
                e.printStackTrace()
            }
        }

        // Wait a bit for Flask to boot, then load UI
        webView.postDelayed({
            webView.loadUrl("http://127.0.0.1:8000/")
        }, 2000)
    }

    override fun onBackPressed() {
        if (webView.canGoBack()) webView.goBack() else super.onBackPressed()
    }
}
