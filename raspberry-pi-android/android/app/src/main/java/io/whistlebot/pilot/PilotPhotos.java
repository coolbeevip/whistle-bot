// SPDX-License-Identifier: Apache-2.0
package io.whistlebot.pilot;

import android.Manifest;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Base64;
import com.getcapacitor.PermissionState;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.getcapacitor.annotation.Permission;
import com.getcapacitor.annotation.PermissionCallback;
import java.io.File;
import java.io.IOException;
import java.io.OutputStream;

@CapacitorPlugin(name = "PilotPhotos", permissions = {
    @Permission(alias = "gallery", strings = {Manifest.permission.WRITE_EXTERNAL_STORAGE})
})
public class PilotPhotos extends Plugin {
    @PluginMethod
    public void save(PluginCall call) {
        if (Build.VERSION.SDK_INT < 29 && getPermissionState("gallery") != PermissionState.GRANTED) {
            if (call.getBoolean("allowPrompt", false)) {
                requestPermissionForAlias("gallery", call, "afterPermission");
            } else {
                call.reject("请松开方向键后拍照，以授权保存");
            }
            return;
        }
        writePhoto(call);
    }

    @PermissionCallback
    private void afterPermission(PluginCall call) {
        if (getPermissionState("gallery") == PermissionState.GRANTED) {
            execute(() -> writePhoto(call));
        } else {
            call.reject("需要存储权限才能保存照片");
        }
    }

    private void writePhoto(PluginCall call) {
        ContentResolver resolver = getContext().getContentResolver();
        Uri photo = null;
        try {
            byte[] jpeg = Base64.decode(call.getString("data", ""), Base64.DEFAULT);
            if (jpeg.length < 2 || jpeg[0] != (byte) 0xff || jpeg[1] != (byte) 0xd8) {
                throw new IOException("Invalid JPEG");
            }
            String name = "Whistle-" + System.currentTimeMillis() + ".jpg";
            ContentValues values = new ContentValues();
            values.put(MediaStore.Images.Media.DISPLAY_NAME, name);
            values.put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg");
            if (Build.VERSION.SDK_INT >= 29) {
                values.put(MediaStore.Images.Media.RELATIVE_PATH, "Pictures/Whistle Pilot");
                values.put(MediaStore.Images.Media.IS_PENDING, 1);
            } else {
                File folder = new File(Environment.getExternalStoragePublicDirectory(
                        Environment.DIRECTORY_PICTURES), "Whistle Pilot");
                if (!folder.isDirectory() && !folder.mkdirs()) throw new IOException("No album");
                values.put(MediaStore.Images.Media.DATA, new File(folder, name).getAbsolutePath());
            }
            photo = resolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values);
            if (photo == null) throw new IOException("No media entry");
            try (OutputStream out = resolver.openOutputStream(photo)) {
                if (out == null) throw new IOException("No output stream");
                out.write(jpeg);
            }
            if (Build.VERSION.SDK_INT >= 29) {
                values.clear();
                values.put(MediaStore.Images.Media.IS_PENDING, 0);
                if (resolver.update(photo, values, null, null) != 1) throw new IOException("Publish failed");
            }
            call.resolve();
        } catch (IOException | RuntimeException error) {
            if (photo != null) resolver.delete(photo, null, null);
            call.reject("照片保存失败，请检查可用空间和相册权限", error);
        }
    }
}
