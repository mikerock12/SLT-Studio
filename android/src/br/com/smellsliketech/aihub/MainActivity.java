package br.com.smellsliketech.aihub;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.view.View;
import android.view.WindowInsets;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

import com.google.android.gms.auth.api.identity.AuthorizationResult;
import com.google.android.gms.auth.api.identity.Identity;
import java.io.ByteArrayInputStream;
import java.io.OutputStream;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Interface local (assets) numa WebView sem acesso à rede: toda chamada ao PC
 * passa pela ponte Java, que fixa o certificado e anexa o token do Keystore.
 * Imagens do chat chegam por https://slt.media/... interceptado aqui.
 */
public class MainActivity extends Activity {
    private static final int GOOGLE = 42;
    private String loginId;
    private static final int PICK_IMAGE = 41;
    private static final String MEDIA_HOST = "slt.media";

    private WebView web;
    private SecureStore store;
    private GoogleSync sync;
    private final ExecutorService pool = Executors.newFixedThreadPool(3);
    private ValueCallback<Uri[]> pendingChooser;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        store = new SecureStore(this);
        sync = new GoogleSync(this);
        web = new WebView(this);
        web.setBackgroundColor(Color.parseColor("#0B1220"));
        getWindow().setStatusBarColor(Color.TRANSPARENT);
        getWindow().setNavigationBarColor(Color.TRANSPARENT);
        // Edge-to-edge (alvo Android 15): a WebView ignora padding, então o contêiner
        // recebe os recuos das barras do sistema, do recorte da câmera e do teclado.
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#0B1220"));
        root.addView(web, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));
        root.setOnApplyWindowInsetsListener((View v, WindowInsets insets) -> {
            if (Build.VERSION.SDK_INT < 30) {
                v.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                        insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
                return insets.consumeSystemWindowInsets();
            }
            int types = WindowInsets.Type.systemBars() | WindowInsets.Type.ime() | WindowInsets.Type.displayCutout();
            android.graphics.Insets i = insets.getInsets(types);
            v.setPadding(i.left, i.top, i.right, i.bottom);
            return WindowInsets.CONSUMED;
        });

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setMediaPlaybackRequiresUserGesture(true);
        s.setSupportZoom(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                return true; // Nunca navega para fora da interface local.
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if ("https".equals(uri.getScheme()) && MEDIA_HOST.equals(uri.getHost()) && "GET".equals(request.getMethod())) {
                    return fetchMedia(uri.getPath());
                }
                return null;
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (pendingChooser != null) pendingChooser.onReceiveValue(null);
                pendingChooser = callback;
                Intent pick = new Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE).setType("image/*");
                for (String type : params.getAcceptTypes()) {
                    // Arquivos de código não têm tipo MIME confiável: a tela confere extensão e tamanho.
                    if (type != null && type.startsWith(".")) pick.setType("*/*");
                }
                startActivityForResult(Intent.createChooser(pick, "Anexar arquivo"), PICK_IMAGE);
                return true;
            }
        });
        web.addJavascriptInterface(new Bridge(), "Hub");
        setContentView(root);
        web.loadUrl("file:///android_asset/index.html");
    }

    private WebResourceResponse fetchMedia(String path) {
        Map<String, String> headers = new HashMap<>();
        headers.put("Cache-Control", "no-store");
        // A página local (file://) precisa ler os pixels para reutilizar a imagem como
        // referência; só esta WebView, que bloqueia qualquer outra navegação, chega aqui.
        headers.put("Access-Control-Allow-Origin", "*");
        try {
            if (path == null || !path.matches("^/m/threads/[A-Za-z0-9_]+/media/[0-9]+$")) throw new Exception("caminho");
            HubClient.Result r = HubClient.request(store, "GET", path, null);
            if (r.status != 200) throw new Exception("status " + r.status);
            String type = r.type != null && r.type.startsWith("video/") ? "video/mp4" : "image/png";
            return new WebResourceResponse(type, null, 200, "OK", headers, new ByteArrayInputStream(r.body));
        } catch (Exception e) {
            return new WebResourceResponse("text/plain", "utf-8", 404, "Not Found", headers,
                    new ByteArrayInputStream(new byte[0]));
        }
    }

    private void loginError() {
        if (loginId != null) reply(loginId, 0, "{\"error\":\"Login não concluído. Verifique a conta e as permissões.\"}");
        loginId = null;
    }

    private void finishLogin(AuthorizationResult auth) {
        if (loginId == null) return;
        if (auth.hasResolution()) {
            try {
                startIntentSenderForResult(auth.getPendingIntent().getIntentSender(), GOOGLE, null, 0, 0, 0);
            } catch (Exception e) { loginError(); }
            return;
        }
        String id = loginId;
        loginId = null;
        pool.execute(() -> {
            try {
                sync.login(auth);
                reply(id, 200, "{}");
            } catch (Exception e) {
                reply(id, 0, "{\"error\":\"Não foi possível confirmar a conta e as três permissões.\"}");
            }
        });
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == GOOGLE) {
            if (result != RESULT_OK || data == null) { loginError(); return; }
            try {
                finishLogin(Identity.getAuthorizationClient(this).getAuthorizationResultFromIntent(data));
            } catch (Exception e) { loginError(); }
            return;
        }
        if (request == PICK_IMAGE && pendingChooser != null) {
            Uri uri = (result == RESULT_OK && data != null) ? data.getData() : null;
            pendingChooser.onReceiveValue(uri == null ? null : new Uri[]{uri});
            pendingChooser = null;
        }
    }

    @Override
    public void onBackPressed() {
        web.evaluateJavascript("window.hubBack && window.hubBack()", value -> {
            if (!"true".equals(value)) MainActivity.super.onBackPressed();
        });
    }

    @Override
    protected void onPause() {
        super.onPause();
        // Avisa o PC que o app saiu da tela (aparece como "celular desligado").
        if (sync.signedIn()) pool.execute(() -> {
            try { sync.tick(new org.json.JSONObject().put("online", false).put("name", Build.MODEL)); } catch (Exception ignored) { }
        });
    }

    @Override
    protected void onDestroy() {
        pool.shutdownNow();
        web.destroy();
        super.onDestroy();
    }

    private void reply(String id, int status, String body) {
        String js = "window.hubDone(" + Json.quote(id) + "," + status + "," + Json.quote(body) + ")";
        runOnUiThread(() -> web.evaluateJavascript(js, null));
    }

    private static String error(Exception e) {
        String msg = e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage();
        if (msg.contains("Certificado do PC mudou")) return "{\"error\":\"" + "Certificado do PC mudou. Pareie de novo." + "\"}";
        return "{\"error\":" + Json.quote("Sem conexão com o PC: " + msg) + "}";
    }

    /** Métodos chamados pela interface local. Rede sempre fora da thread principal. */
    final class Bridge {
        @JavascriptInterface
        public String info() {
            return "{\"paired\":" + store.paired() + ",\"host\":" + Json.quote(store.host()) + ",\"port\":" + store.port()
                    + ",\"device\":" + Json.quote(Build.MANUFACTURER + " " + Build.MODEL) + "}";
        }

        @JavascriptInterface
        public void pair(String id, String host, int port, String code, String deviceName) {
            pool.execute(() -> {
                try {
                    String[] fp = new String[1];
                    HubClient.Result r = HubClient.pair(host.trim(), port, code, deviceName, fp);
                    if (r.status == 200) {
                        String body = r.text();
                        String token = field(body, "token");
                        String device = field(body, "device_id");
                        if (token == null || !fp[0].equalsIgnoreCase(field(body, "fingerprint"))) {
                            throw new Exception("resposta de pareamento inválida");
                        }
                        store.save(host.trim(), port, fp[0], token, device);
                        reply(id, 200, "{\"ok\":true}");
                    } else {
                        reply(id, r.status, r.text());
                    }
                } catch (Exception e) {
                    reply(id, 0, error(e));
                }
            });
        }

        @JavascriptInterface
        public void request(String id, String method, String path, String json) {
            pool.execute(() -> {
                try {
                    if (!path.startsWith("/m/")) throw new Exception("rota inválida");
                    HubClient.Result r = HubClient.request(store, method, path, json);
                    reply(id, r.status, r.text());
                } catch (Exception e) {
                    reply(id, 0, error(e));
                }
            });
        }

        // --- PC e celular juntos (Google Drive, pasta oculta do app) ---

        @JavascriptInterface
        public String syncInfo() {
            return "{\"configured\":" + sync.configured() + ",\"signed_in\":" + sync.signedIn()
                    + ",\"email_masked\":" + Json.quote(sync.emailMasked()) + "}";
        }

        @JavascriptInterface
        public void syncLogin(String id) {
            runOnUiThread(() -> {
                if (loginId != null) {
                    reply(id, 0, "{\"error\":\"Já há um login em andamento.\"}");
                    return;
                }
                loginId = id;
                try {
                    Identity.getAuthorizationClient(MainActivity.this).authorize(sync.request())
                            .addOnSuccessListener(MainActivity.this, MainActivity.this::finishLogin)
                            .addOnFailureListener(MainActivity.this, e -> loginError());
                } catch (Exception e) { loginError(); }
            });
        }

        /** Grava o estado do celular e devolve o do PC; o app chama a cada 20 s com a tela aberta. */
        @JavascriptInterface
        public void syncTick(String id, String stateJson) {
            pool.execute(() -> {
                try {
                    org.json.JSONObject state = new org.json.JSONObject(stateJson == null ? "{}" : stateJson);
                    state.put("name", "Android");
                    org.json.JSONObject pc = sync.tick(state);
                    reply(id, 200, pc == null ? "{}" : pc.toString());
                } catch (Exception e) {
                    reply(id, 0, "{\"error\":" + Json.quote(String.valueOf(e.getMessage())) + "}");
                }
            });
        }

        /** Títulos e textos dos chats, quando a pessoa ligou esta opção no PC. */
        @JavascriptInterface
        public void syncChats(String id) {
            pool.execute(() -> {
                try {
                    String chats = sync.chats();
                    reply(id, 200, chats == null ? "{}" : chats);
                } catch (Exception e) {
                    reply(id, 0, "{\"error\":" + Json.quote(String.valueOf(e.getMessage())) + "}");
                }
            });
        }

        @JavascriptInterface
        public void syncCommand(String id, String action, String argsJson) {
            pool.execute(() -> {
                try {
                    String cid = sync.sendCommand(action, new org.json.JSONObject(argsJson == null ? "{}" : argsJson));
                    reply(id, 200, "{\"id\":" + Json.quote(cid) + "}");
                } catch (Exception e) {
                    reply(id, 0, "{\"error\":" + Json.quote(String.valueOf(e.getMessage())) + "}");
                }
            });
        }

        @JavascriptInterface
        public void syncLogout(String id) {
            pool.execute(() -> { sync.logout(); reply(id, 200, "{}"); });
        }

        /** Sem o PC: abre o caderno do SLT Studio no Colab, no navegador, com a conta da pessoa. */
        @JavascriptInterface
        public boolean openColabNotebook() {
            String url = notebookUrl();
            if (!url.startsWith("https://colab.research.google.com/")) return false;
            runOnUiThread(() -> startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url))));
            return true;
        }

        // --- Sobre: versão e atualização manual pelo portal ---

        @JavascriptInterface
        public String aboutInfo() {
            return "{\"version\":" + Json.quote(appVersion()) + "}";
        }

        @JavascriptInterface
        public void checkUpdate(String id) {
            pool.execute(() -> {
                try {
                    reply(id, 200, AppUpdate.check(appVersion()).toString());
                } catch (Exception e) {
                    reply(id, 0, "{\"error\":" + Json.quote("Não consegui consultar o portal: " + e.getMessage()) + "}");
                }
            });
        }

        @JavascriptInterface
        public void openUpdatePage() {
            runOnUiThread(() -> startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(AppUpdate.PAGE))));
        }

        @JavascriptInterface
        public void setHost(String host, int port) {
            store.updateHost(host.trim(), port);
        }

        @JavascriptInterface
        public void unpair() {
            store.clear();
        }

        /** Salva PNG/MP4 em Imagens/Filmes e, para vídeo, abre no player do sistema. */
        @JavascriptInterface
        public void saveMedia(String id, String tid, String mid, boolean open) {
            pool.execute(() -> {
                try {
                    String path = "/m/threads/" + tid + "/media/" + mid;
                    if (!path.matches("^/m/threads/[A-Za-z0-9_]+/media/[0-9]+$")) throw new Exception("rota inválida");
                    HubClient.Result r = HubClient.request(store, "GET", path, null);
                    if (r.status != 200) throw new Exception("status " + r.status);
                    boolean video = r.type != null && r.type.startsWith("video/");
                    ContentValues v = new ContentValues();
                    v.put(MediaStore.MediaColumns.DISPLAY_NAME, "slt-studio-" + mid + (video ? ".mp4" : ".png"));
                    v.put(MediaStore.MediaColumns.MIME_TYPE, video ? "video/mp4" : "image/png");
                    v.put(MediaStore.MediaColumns.RELATIVE_PATH,
                            (video ? Environment.DIRECTORY_MOVIES : Environment.DIRECTORY_PICTURES) + "/SLT Studio");
                    Uri target = getContentResolver().insert(video ? MediaStore.Video.Media.EXTERNAL_CONTENT_URI
                            : MediaStore.Images.Media.EXTERNAL_CONTENT_URI, v);
                    if (target == null) throw new Exception("galeria indisponível");
                    try (OutputStream os = getContentResolver().openOutputStream(target)) {
                        os.write(r.body);
                    }
                    if (open) {
                        Intent view = new Intent(Intent.ACTION_VIEW).setDataAndType(target, video ? "video/mp4" : "image/png")
                                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                        runOnUiThread(() -> startActivity(Intent.createChooser(view, "Abrir com")));
                    }
                    reply(id, 200, "{\"ok\":true}");
                } catch (Exception e) {
                    reply(id, 0, error(e));
                }
            });
        }
    }

    private String appVersion() {
        try {
            return getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (Exception e) {
            return "0";
        }
    }

    /** Endereço do caderno, definido no build (assets/studio.json); vazio se não houver. */
    private String notebookUrl() {
        try (java.io.InputStream in = getAssets().open("studio.json")) {
            java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream();
            byte[] buf = new byte[4096];
            for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
            String text = new String(out.toByteArray(), java.nio.charset.StandardCharsets.UTF_8).replace("\uFEFF", "");
            return new org.json.JSONObject(text).optString("colab_notebook_url", "");
        } catch (Exception e) {
            return "";
        }
    }

    /** Extrai um campo de texto simples de um JSON plano retornado pelo PC. */
    static String field(String json, String name) {
        java.util.regex.Matcher m = java.util.regex.Pattern
                .compile("\"" + name + "\"\\s*:\\s*\"([^\"\\\\]*)\"").matcher(json);
        return m.find() ? m.group(1) : null;
    }
}
