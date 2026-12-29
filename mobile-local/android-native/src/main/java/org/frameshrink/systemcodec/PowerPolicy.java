package org.frameshrink.systemcodec;

import android.content.Context;
import android.os.BatteryManager;
import android.os.PowerManager;

/** Never pause an active MediaCodec operation. Gate new work at safe boundaries only. */
final class PowerPolicy {
    static String reason(Context app, boolean cool, boolean charge) {
        BatteryManager battery=app.getSystemService(BatteryManager.class);
        PowerManager power=app.getSystemService(PowerManager.class);
        boolean charging=battery!=null && battery.isCharging();
        int level=battery==null?-1:battery.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY);
        if(charge && !charging)return "等待连接充电器";
        if(cool && !charging && level>=0 && level<20)return "电量不足 20%，等待充电";
        if(cool && power!=null && power.getCurrentThermalStatus()>=PowerManager.THERMAL_STATUS_SEVERE)
            return "设备过热，等待降温";
        return "";
    }
}