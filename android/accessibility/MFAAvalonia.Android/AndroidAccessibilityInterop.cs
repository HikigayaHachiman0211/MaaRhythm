using Android.App;
using Android.Content;
using Android.Content.PM;
using Android.OS;
using Android.Provider;
using Android.Runtime;
using Android.Widget;
using System;
using System.Threading;
using System.Threading.Tasks;

namespace MFAAvalonia.Android;

internal static class AndroidAccessibilityInterop
{
    private const string Service = "com/fox/MFAAvalonia/MfaAccessibilityService";
    private const string Capture = "com/fox/MFAAvalonia/MfaScreenCaptureService";
    internal const int CaptureRequestCode = 4702;
    private static WeakReference<Activity>? _captureActivity;
    private static ScreenOrientation? _orientationBeforeCapture;
    private static volatile bool _permissionRequestPending;
    private static int _captureRequestGeneration;

    internal static bool Enabled => Boolean(Service, "isEnabled");
    internal static bool Capturing => Boolean(Capture, "isRunning");
    internal static bool HasCaptureSession => Boolean(Capture, "hasSession");
    internal static string Status => String(Service, "status");
    internal static string ForegroundPackage => String(Service, "foregroundPackage");
    internal static int Width => Integer(Capture, "width");
    internal static int Height => Integer(Capture, "height");
    internal static bool Arm() => Boolean(Service, "arm");
    internal static bool CanBeginRun() => Enabled && HasCaptureSession;
    internal static void StopInput() => Void(Service, "stopInput", "()V", []);
    internal static void UsePrivilegedInput() => Void("com/fox/MFAAvalonia/MfaNativeBridge", "setAccessibilityInput", "(Z)V", [new JValue(false)]);

    internal static void Prepare(Activity activity)
    {
        activity.RunOnUiThread(() =>
        {
            try
            {
                if (!Enabled)
                {
                    activity.StartActivity(new Intent(Settings.ActionAccessibilitySettings));
                    Toast.MakeText(activity, "请启用 MaaRhythm 游戏操作，然后返回点准备权限", ToastLength.Long)?.Show();
                }
                else
                {
                    if (HasCaptureSession || _permissionRequestPending) return;
                    _permissionRequestPending = true;
                    var generation = Interlocked.Increment(ref _captureRequestGeneration);
                    _captureActivity = new WeakReference<Activity>(activity);
                    _orientationBeforeCapture ??= activity.RequestedOrientation;
                    activity.RequestedOrientation = ScreenOrientation.SensorLandscape;
                    new Handler(Looper.MainLooper!).PostDelayed(() =>
                    {
                        if (generation != Volatile.Read(ref _captureRequestGeneration)) return;
                        try { Void(Capture, "request", "(Landroid/app/Activity;)V", [new JValue(activity)]); }
                        catch (Exception error)
                        {
                            _permissionRequestPending = false;
                            RestoreOrientation();
                            Toast.MakeText(activity, error.Message, ToastLength.Long)?.Show();
                        }
                    }, 350);
                }
            }
            catch (Exception error)
            {
                _permissionRequestPending = false;
                RestoreOrientation();
                global::Android.Util.Log.Error("MfaAccessibility", error.ToString());
                Toast.MakeText(activity, error.Message, ToastLength.Long)?.Show();
            }
        });
    }

    internal static void PermissionResult(Activity activity, Result result, Intent? data)
    {
        if (!_permissionRequestPending) return;
        _permissionRequestPending = false;
        try
        {
            Void(Capture, "permissionResult", "(Landroid/app/Activity;ILandroid/content/Intent;)V",
                [new JValue(activity), new JValue((int)result), new JValue(data)]);
        }
        finally
        {
            if (result != Result.Ok || data == null || !HasCaptureSession) RestoreOrientation();
        }
    }

    internal static async Task WaitForCaptureAsync(CancellationToken token)
    {
        var deadline = System.Environment.TickCount64 + 12000;
        while (System.Environment.TickCount64 < deadline)
        {
            token.ThrowIfCancellationRequested();
            if (!Enabled || !HasCaptureSession) throw new InvalidOperationException(Status);
            if (Capturing && Arm()) return;
            await Task.Delay(100, token);
        }
        throw new InvalidOperationException("录屏授权有效，但画面尚未准备好，请停止录屏后重试。" + Status);
    }

    internal static string ResolveTargetPackage(string? resource)
    {
        var candidates = resource switch
        {
            "holodori_jp" => new[]
            {
                "game.qualiarts.hololive.dreams.jp",
                "jp.qualiarts.holodreams",
                "game.qualiarts.hololive.dreams.com",
            },
            "holodori_cn" => new[]
            {
                "com.cover.holodreams.cn",
                "game.qualiarts.hololive.dreams.com",
                "game.qualiarts.hololive.dreams.jp",
                "jp.qualiarts.holodreams",
            },
            "bandori_cn" => new[] { "com.bilibili.bangdream" },
            "bandori_jp" => new[] { "jp.co.craftegg.band" },
            "ournotes_cn" => new[] { "com.bilibili.ournotes" },
            "ournotes_jp" => new[] { "jp.bushiroad.ournotes" },
            _ => throw new InvalidOperationException("无法确定所选资源对应的游戏，请重新选择游戏资源。")
        };

        var pm = TryGetServiceContext()?.PackageManager ?? global::Android.App.Application.Context?.PackageManager;
        if (pm != null)
        {
            foreach (var candidate in candidates)
            {
                try
                {
                    if (pm.GetLaunchIntentForPackage(candidate) != null)
                        return candidate;
                }
                catch
                {
                    // Ignore package visibility/lookup failure and try next candidate.
                }
            }
        }
        return candidates[0];
    }

    internal static async Task WaitForGameAsync(string? resource, CancellationToken token)
    {
        var package = ResolveTargetPackage(resource);
        var cls = JNIEnv.FindClass(Service);
        using var target = new Java.Lang.String(package);
        int result;
        try
        {
            result = JNIEnv.CallStaticIntMethod(cls,
                JNIEnv.GetStaticMethodID(cls, "prepareGame", "(Ljava/lang/String;)I"), [new JValue(target)]);
        }
        finally { JNIEnv.DeleteGlobalRef(cls); }
        if (result != 0) throw new InvalidOperationException("无法切换到所选游戏。" + Status);
        var deadline = System.Environment.TickCount64 + 60000;
        while (System.Environment.TickCount64 < deadline)
        {
            token.ThrowIfCancellationRequested();
            if (!Enabled || !HasCaptureSession) throw new InvalidOperationException(Status);
            if (Boolean(Service, "targetReady")) return;
            await Task.Delay(100, token);
        }
        throw new InvalidOperationException("未等到所选游戏的横屏画面，请进入游戏后重试；录屏授权仍保留。" + Status);
    }

    internal static void StopCapture(Context context)
    {
        _permissionRequestPending = false;
        Interlocked.Increment(ref _captureRequestGeneration);
        try { Void(Capture, "stopCapture", "(Landroid/content/Context;)V", [new JValue(context)]); }
        finally { RestoreOrientation(); }
    }

    internal static void RestoreOrientation()
    {
        var previous = _orientationBeforeCapture;
        _orientationBeforeCapture = null;
        var captureActivity = _captureActivity;
        _captureActivity = null;
        if (previous is not { } orientation || captureActivity == null ||
            !captureActivity.TryGetTarget(out var activity)) return;
        activity.RunOnUiThread(() =>
        {
            if (!activity.IsFinishing && !activity.IsDestroyed) activity.RequestedOrientation = orientation;
        });
    }

    internal static Context? TryGetServiceContext()
    {
        var cls = JNIEnv.FindClass(Service);
        try
        {
            var ptr = JNIEnv.CallStaticObjectMethod(cls, JNIEnv.GetStaticMethodID(cls, "serviceContext", "()Landroid/content/Context;"));
            return ptr == IntPtr.Zero ? null : Java.Lang.Object.GetObject<Context>(ptr, JniHandleOwnership.TransferLocalRef);
        }
        catch { return null; }
        finally { JNIEnv.DeleteGlobalRef(cls); }
    }

    private static bool Boolean(string type, string method)
    {
        var cls = JNIEnv.FindClass(type);
        try { return JNIEnv.CallStaticBooleanMethod(cls, JNIEnv.GetStaticMethodID(cls, method, "()Z")); }
        finally { JNIEnv.DeleteGlobalRef(cls); }
    }
    private static int Integer(string type, string method)
    {
        var cls = JNIEnv.FindClass(type);
        try { return JNIEnv.CallStaticIntMethod(cls, JNIEnv.GetStaticMethodID(cls, method, "()I")); }
        finally { JNIEnv.DeleteGlobalRef(cls); }
    }
    private static string String(string type, string method)
    {
        var cls = JNIEnv.FindClass(type);
        try
        {
            var value = JNIEnv.CallStaticObjectMethod(cls, JNIEnv.GetStaticMethodID(cls, method, "()Ljava/lang/String;"));
            return JNIEnv.GetString(value, JniHandleOwnership.TransferLocalRef) ?? string.Empty;
        }
        finally { JNIEnv.DeleteGlobalRef(cls); }
    }
    private static void Void(string type, string method, string signature, JValue[] args)
    {
        var cls = JNIEnv.FindClass(type);
        try { JNIEnv.CallStaticVoidMethod(cls, JNIEnv.GetStaticMethodID(cls, method, signature), args); }
        finally { JNIEnv.DeleteGlobalRef(cls); }
    }
}
