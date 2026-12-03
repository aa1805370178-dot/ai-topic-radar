package app.airadar.mobile;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

final class Credentials {
    private final SharedPreferences entries;
    private static final String ANDROID_KEYSTORE = "AndroidKeyStore";

    Credentials(Context context) {
        entries = context.getSharedPreferences("radar_credentials", Context.MODE_PRIVATE);
    }

    boolean contains(String name) { return entries.contains(name); }

    private static String alias(String name) { return "radar." + name; }

    private static KeyStore store() throws Exception {
        KeyStore store = KeyStore.getInstance(ANDROID_KEYSTORE);
        store.load(null);
        return store;
    }

    String read(String name) throws Exception {
        String value = entries.getString(name, "");
        if (value.isEmpty()) return "";
        String[] parts = value.split("\\.", 2);
        SecretKey key = (SecretKey) store().getKey(alias(name), null);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(128, Base64.decode(parts[0], Base64.NO_WRAP)));
        return new String(cipher.doFinal(Base64.decode(parts[1], Base64.NO_WRAP)), StandardCharsets.UTF_8);
    }

    void save(String name, String value) throws Exception {
        String alias = alias(name);
        SecretKey key = (SecretKey) store().getKey(alias, null);
        if (key == null) {
            KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE);
            generator.init(new KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).setKeySize(256).build());
            key = generator.generateKey();
        }
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key);
        String encrypted = Base64.encodeToString(cipher.getIV(), Base64.NO_WRAP) + "." +
                Base64.encodeToString(cipher.doFinal(value.getBytes(StandardCharsets.UTF_8)), Base64.NO_WRAP);
        if (!entries.edit().putString(name, encrypted).commit()) throw new java.io.IOException("凭证保存失败");
    }

    void clear(String name) throws Exception {
        if (!entries.edit().remove(name).commit()) throw new java.io.IOException("凭证清除失败");
        store().deleteEntry(alias(name));
    }
}
