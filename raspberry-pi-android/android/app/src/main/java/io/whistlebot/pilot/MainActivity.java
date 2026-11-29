package io.whistlebot.pilot;

import android.os.Bundle;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(Bundle state) {
        registerPlugin(PilotDiscovery.class);
        super.onCreate(state);
    }
}
