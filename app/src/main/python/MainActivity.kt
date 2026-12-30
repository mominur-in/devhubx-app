package org.devhubx.app

import android.annotation.SuppressLint
import android.os.Bundle
import android.webkit.WebView
import android.webkit.WebViewClient
import android.webkit.WebChromeClient
import androidx.appcompat.app.AppCompatActivity
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File
import kotlin.concurrent.thread

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        // 1. Copy ffmpeg binary from assets to filesDir
        val ffmpegOut = File(filesDir, "ffmpeg")
        if (!ffmpegOut.exists()) {
            try {
                assets.open("ffmpeg").use { input ->
                    ffmpegOut.outputStream().use { output ->
                        input.copyTo(output)
                    }
                }
                ffmpegOut.setExecutable(true)
            } catch (e: Exception) {
                e.printStackTrace()
            }
        }

        // 2. Set env vars for Python
        System.setProperty("DEVHUBX_HOME", filesDir.absolutePath)

        // 3. Setup WebView
        webView = WebView(this)
        webView.settings.javaScriptEnabled = true
        webView.settings.domStorageEnabled = true
        webView.settings.mediaPlaybackRequiresUserGesture = false
        webView.settings.allowFileAccess = true
        webView.settings.allowContentAccess = true
        webView.webViewClient = WebViewClient()
        webView.webChromeClient = WebChromeClient()
        setContentView(webView)

        // 4. Start Python Flask backend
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

        // 5. Load UI after backend boots
        webView.postDelayed({
            webView.loadUrl("http://127.0.0.1:8000/")
        }, 2500)
    }

    override fun onBackPressed() {
        if (webView.canGoBack()) webView.goBack() else super.onBackPressed()
    }
}
