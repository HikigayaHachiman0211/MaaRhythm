using Android.App;
using Android.Content;
using MFAAvalonia.Helper;

namespace MFAAvalonia.Android;

[BroadcastReceiver(Name = "com.fox.mfa.AndroidAccessibilityStopReceiver", Exported = false)]
public sealed class AndroidAccessibilityStopReceiver : BroadcastReceiver
{
    public const string ActionTogglePause = "com.fox.mfa.ACTION_TOGGLE_PAUSE";

    public override void OnReceive(Context? context, Intent? intent)
    {
        if (string.Equals(intent?.Action, ActionTogglePause, System.StringComparison.Ordinal))
        {
            MobileRunConfiguration.ToggleTaskPaused?.Invoke();
            return;
        }
        if (intent?.GetBooleanExtra("capture_stopped", false) == true)
            AndroidAccessibilityInterop.RestoreOrientation();
        PlatformRunProgress.RequestStop?.Invoke();
    }
}
