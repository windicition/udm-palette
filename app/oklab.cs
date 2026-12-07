using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;

public class Mem {
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, int size, out int read);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool CloseHandle(IntPtr h);
}

// 呼起/收起要用的：谁在前台、鼠标左键/Alt 状态
public class Win {
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] public static extern short GetAsyncKeyState(int vk);
    // 认进程用：EnumWindows 的返回顺序就是 Z 序，最上面那个最先给
    public delegate bool EnumProc(IntPtr h, IntPtr extra);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr extra);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetWindowTextW(IntPtr h, System.Text.StringBuilder s, int n);
}

public class OkLab
{
    public const double CMAX = 0.37;

    static double Gamma(double c)
    {
        c = c <= 0.0031308 ? 12.92 * c : 1.055 * Math.Pow(c, 1.0 / 2.4) - 0.055;
        return Math.Max(0.0, Math.Min(1.0, c));
    }

    static void LinearRgb(double L, double a, double b, out double r, out double g, out double bb)
    {
        double l_ = L + 0.3963377774 * a + 0.2158037573 * b;
        double m_ = L - 0.1055613458 * a - 0.0638541728 * b;
        double s_ = L - 0.0894841775 * a - 1.2914855480 * b;
        double l = l_ * l_ * l_, m = m_ * m_ * m_, s = s_ * s_ * s_;
        r = 4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s;
        g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s;
        bb = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s;
    }

    static bool Fits(double L, double c, double rad)
    {
        double r, g, bb;
        LinearRgb(L, c * Math.Cos(rad), c * Math.Sin(rad), out r, out g, out bb);
        return r >= -0.0005 && r <= 1.0005 && g >= -0.0005 && g <= 1.0005 && bb >= -0.0005 && bb <= 1.0005;
    }

    static Color Make(double L, double c, double rad)
    {
        double r, g, bb;
        LinearRgb(L, c * Math.Cos(rad), c * Math.Sin(rad), out r, out g, out bb);
        return Color.FromArgb(255,
            (int)Math.Round(Gamma(r) * 255),
            (int)Math.Round(Gamma(g) * 255),
            (int)Math.Round(Gamma(bb) * 255));
    }

    // OKLCH -> sRGB. Out-of-gamut chroma is clamped by bisection so the wheel
    // edge stays smooth instead of showing quantised rings.
    public static Color ToColor(double L, double C, double H)
    {
        double rad = H * Math.PI / 180.0;
        if (Fits(L, C, rad)) return Make(L, C, rad);
        double lo = 0.0, hi = C;
        for (int i = 0; i < 9; i++)
        {
            double mid = (lo + hi) * 0.5;
            if (Fits(L, mid, rad)) lo = mid; else hi = mid;
        }
        return Make(L, lo, rad);
    }

    public static string ToHex(Color c)
    {
        return string.Format("#{0:X2}{1:X2}{2:X2}", c.R, c.G, c.B);
    }

    static double Srgb(byte v)
    {
        double c = v / 255.0;
        return c <= 0.04045 ? c / 12.92 : Math.Pow((c + 0.055) / 1.055, 2.4);
    }

    // sRGB -> OKLCH, so the panel can follow the app's real colour instead of
    // pretending HSV V is lightness (V=100 does not mean L=1 -- a pure saturated
    // colour sits around L 0.6-0.75, and using V dragged the wheel to white).
    public static double[] FromColor(Color c)
    {
        double r = Srgb(c.R), g = Srgb(c.G), b = Srgb(c.B);
        double l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b;
        double m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b;
        double s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b;
        double l_ = Math.Pow(l, 1.0 / 3.0), m_ = Math.Pow(m, 1.0 / 3.0), s_ = Math.Pow(s, 1.0 / 3.0);
        double L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_;
        double A = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_;
        double B = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_;
        double C = Math.Sqrt(A * A + B * B);
        double H = Math.Atan2(B, A) * 180.0 / Math.PI;
        if (H < 0) H += 360.0;
        return new double[] { L, C, H };
    }

    // The neutral axis at one lightness: what "no chroma" looks like there.
    // Out-of-gamut areas of the wheel are painted with this, so the unreachable
    // region reads as grey instead of being clipped onto the gamut edge (which
    // used to make a wide band of identical, misleading colour).
    static Color Grey(double L)
    {
        double r, g, b;
        LinearRgb(L, 0.0, 0.0, out r, out g, out b);
        return Color.FromArgb(255,
            (int)Math.Round(Gamma(r) * 255),
            (int)Math.Round(Gamma(g) * 255),
            (int)Math.Round(Gamma(b) * 255));
    }

    // Paint the hue/chroma wheel for one lightness value.
    public static void RenderWheel(Bitmap bmp, double L)
    {
        int w = bmp.Width, h = bmp.Height;
        double cx = (w - 1) / 2.0, cy = (h - 1) / 2.0, R = Math.Min(cx, cy);
        Color grey = Grey(L);
        BitmapData d = bmp.LockBits(new Rectangle(0, 0, w, h), ImageLockMode.WriteOnly, PixelFormat.Format32bppArgb);
        byte[] buf = new byte[d.Stride * h];
        for (int y = 0; y < h; y++)
        {
            int row = y * d.Stride;
            for (int x = 0; x < w; x++)
            {
                double dx = x - cx, dy = y - cy;
                double rr = Math.Sqrt(dx * dx + dy * dy) / R;
                int off = row + x * 4;
                if (rr > 1.0)
                {
                    buf[off + 3] = 0;
                    continue;
                }
                double hue = Math.Atan2(-dy, dx) * 180.0 / Math.PI;
                if (hue < 0) hue += 360.0;
                double rad = hue * Math.PI / 180.0;
                double chroma = rr * CMAX;
                Color c = Fits(L, chroma, rad) ? Make(L, chroma, rad) : grey;
                buf[off] = c.B; buf[off + 1] = c.G; buf[off + 2] = c.R; buf[off + 3] = 255;
            }
        }
        System.Runtime.InteropServices.Marshal.Copy(buf, 0, d.Scan0, buf.Length);
        bmp.UnlockBits(d);
    }

    // Largest chroma sRGB can still hold at this lightness/hue.  Used both to draw
    // grey over the unreachable part of the wheel and to pin the marker to the
    // gamut edge instead of letting the ring sit on that grey.
    public static double MaxChroma(double L, double H)
    {
        double rad = H * Math.PI / 180.0;
        if (Fits(L, CMAX, rad)) return CMAX;
        double lo = 0.0, hi = CMAX;
        for (int i = 0; i < 12; i++)
        {
            double mid = (lo + hi) * 0.5;
            if (Fits(L, mid, rad)) lo = mid; else hi = mid;
        }
        return lo;
    }

    // Ring marking the current colour on the wheel: hue = angle, chroma = radius
    // (same mapping RenderWheel uses).  A dark halo under a white ring keeps it
    // readable on every hue, including the light ones.
    public static void DrawMarker(Bitmap bmp, double L, double H, double C)
    {
        int w = bmp.Width, h = bmp.Height;
        double cx = (w - 1) / 2.0, cy = (h - 1) / 2.0, R = Math.Min(cx, cy);
        double cc = Math.Max(0.0, Math.Min(MaxChroma(L, H), C));
        double rr = (cc / CMAX) * R;
        double rad = H * Math.PI / 180.0;
        float x = (float)(cx + Math.Cos(rad) * rr);
        float y = (float)(cy - Math.Sin(rad) * rr);
        using (Graphics g = Graphics.FromImage(bmp))
        {
            g.SmoothingMode = SmoothingMode.AntiAlias;
            using (Pen halo = new Pen(Color.FromArgb(205, 0, 0, 0), 3.6f))
                g.DrawEllipse(halo, x - 7.0f, y - 7.0f, 14.0f, 14.0f);
            using (Pen ring = new Pen(Color.White, 1.7f))
                g.DrawEllipse(ring, x - 7.0f, y - 7.0f, 14.0f, 14.0f);
        }
    }

    // Vertical strip: lightness 1 at the top, 0 at the bottom, at one hue/chroma.
    public static void RenderLightness(Bitmap bmp, double C, double H)
    {
        int w = bmp.Width, h = bmp.Height;
        BitmapData d = bmp.LockBits(new Rectangle(0, 0, w, h), ImageLockMode.WriteOnly, PixelFormat.Format32bppArgb);
        byte[] buf = new byte[d.Stride * h];
        for (int y = 0; y < h; y++)
        {
            double L = 1.0 - (double)y / (h - 1);
            Color c = ToColor(L, C, H);
            int row = y * d.Stride;
            for (int x = 0; x < w; x++)
            {
                int off = row + x * 4;
                buf[off] = c.B; buf[off + 1] = c.G; buf[off + 2] = c.R; buf[off + 3] = 255;
            }
        }
        System.Runtime.InteropServices.Marshal.Copy(buf, 0, d.Scan0, buf.Length);
        bmp.UnlockBits(d);
    }
}
