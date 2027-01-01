// Abre o site da Sideral numa janela propria, sem barra de endereco, usando o Edge ou o Chrome do computador.
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using Microsoft.Win32;
[assembly: AssemblyTitle("Sideral Meteorologia")]
[assembly: AssemblyProduct("Sideral Meteorologia")]
[assembly: AssemblyCompany("Sideral Meteorologia")]
[assembly: AssemblyVersion("1.0.0.0")]
static class Sideral
{
    const string Site = "https://sideralmeteorologia.com.br/";
    static string Acha(string exe)
    {
        foreach (RegistryKey raiz in new[] { Registry.CurrentUser, Registry.LocalMachine })
            using (RegistryKey k = raiz.OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\" + exe))
            {
                string p = k == null ? null : k.GetValue("") as string;
                if (!string.IsNullOrEmpty(p) && File.Exists(p = p.Trim('"'))) return p;
            }
        string pf = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86);
        string fixo = Path.Combine(pf, @"Microsoft\Edge\Application\msedge.exe");
        return exe == "msedge.exe" && File.Exists(fixo) ? fixo : null;
    }
    [STAThread]
    static void Main(string[] a)
    {
        string pagina = a.Length > 0 && (a[0] == "nowcasting" || a[0] == "sideralweb") ? a[0] : "";
        string url = Site + pagina + "?app=windows", b = Acha("msedge.exe") ?? Acha("chrome.exe");
        try { if (b != null) { Process.Start(new ProcessStartInfo(b, "--app=" + url + " --start-maximized") { UseShellExecute = false }); return; } } catch (Exception) { }
        Process.Start(new ProcessStartInfo(url) { UseShellExecute = true });
    }
}
