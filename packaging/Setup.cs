using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;
using Microsoft.Win32;

class Setup {
 const string Version = "0.1.0-preview.1";
 const string Label = "ArchaeoHub " + Version;
 const string Reg = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\ArchaeoHub-" + Version;
 [STAThread] static int Main(string[] args) {
   bool qa = args.Length == 2 && (args[0]=="--qa-install" || args[0]=="--qa-uninstall");
   string parent = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"ArchaeoHub","Apps");
   if(qa) {
     parent = Path.GetFullPath(args[1]);
     if(!Path.GetFileName(parent.TrimEnd('\\')).StartsWith("archaeohub-qa-",StringComparison.OrdinalIgnoreCase)) return 3;
   }
   string app = Path.Combine(parent,Version);
   try {
     bool remove = qa ? args[0]=="--qa-uninstall" : args.Length==1 && args[0]=="--uninstall";
     string link = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs),Label+".lnk");
     if(remove) {
       if(!qa && MessageBox.Show("卸载程序？本机报告库会保留。","考古智汇",MessageBoxButtons.OKCancel)!=DialogResult.OK) return 0;
       if(Directory.Exists(app)) {
         if(qa) Directory.Delete(app,true);
         else {
           // The copied uninstaller is in the installed directory. Wait for it to exit.
           var ps = new ProcessStartInfo("powershell.exe","-NoProfile -NonInteractive -WindowStyle Hidden -Command \"Wait-Process -Id "+Process.GetCurrentProcess().Id+" -Timeout 15 -ErrorAction SilentlyContinue; Remove-Item -LiteralPath '"+app.Replace("'","''")+"' -Recurse -Force\""); 
           ps.UseShellExecute=false; ps.CreateNoWindow=true; Process.Start(ps);
         }
       }
       if(!qa) { if(File.Exists(link)) File.Delete(link); Registry.CurrentUser.DeleteSubKeyTree(Reg,false); }
       return 0;
     }
     if(!Environment.Is64BitOperatingSystem) throw new Exception("需要 64 位 Windows。");
     if(!qa && MessageBox.Show("仅安装程序，不覆盖已有报告。首次启动需要 64 位 Python 3.11–3.13 和网络下载依赖。","安装考古智汇预览版",MessageBoxButtons.OKCancel)!=DialogResult.OK) return 0;
     Directory.CreateDirectory(parent);
     if(!Directory.Exists(app)) {
       string scratch=Path.Combine(parent,".setup-"+Guid.NewGuid().ToString("N"));
       Directory.CreateDirectory(scratch);
       try {
         using (Stream s=Assembly.GetExecutingAssembly().GetManifestResourceStream("client.zip"))
         using (var zip=new ZipArchive(s,ZipArchiveMode.Read)) {
           foreach(var e in zip.Entries) {
             string dest=Path.GetFullPath(Path.Combine(scratch,e.FullName));
             if(!dest.StartsWith(scratch+"\\",StringComparison.OrdinalIgnoreCase)) throw new Exception("安装包路径无效。");
             if(e.Name.Length==0) { Directory.CreateDirectory(dest); continue; }
             Directory.CreateDirectory(Path.GetDirectoryName(dest));
             e.ExtractToFile(dest,false);
           }
         }
         File.Copy(Assembly.GetExecutingAssembly().Location,Path.Combine(scratch,"Uninstall.exe"));
         Directory.Move(scratch,app);
       } catch { if(Directory.Exists(scratch)) Directory.Delete(scratch,true); throw; }
     }
     if(!qa) {
       using(var key=Registry.CurrentUser.CreateSubKey(Reg)) {
         key.SetValue("DisplayName",Label);
         key.SetValue("DisplayVersion",Version);
         key.SetValue("InstallLocation",app);
         key.SetValue("UninstallString","\""+Path.Combine(app,"Uninstall.exe")+"\" --uninstall");
         key.SetValue("NoModify",1);
         key.SetValue("NoRepair",1);
       }
       var shellType=Type.GetTypeFromProgID("WScript.Shell");
       dynamic shell=Activator.CreateInstance(shellType);
       dynamic shortcut=shell.CreateShortcut(link);
       shortcut.TargetPath=Path.Combine(app,"Start-ArchaeoHub.cmd");
       shortcut.WorkingDirectory=app;
       shortcut.IconLocation=Path.Combine(app,"assets","favicon.ico");
       shortcut.Save();
       if(MessageBox.Show("安装完成。现在启动考古智汇？","考古智汇",MessageBoxButtons.YesNo)==DialogResult.Yes)
         Process.Start(new ProcessStartInfo(Path.Combine(app,"Start-ArchaeoHub.cmd")){WorkingDirectory=app,UseShellExecute=true});
     }
     return 0;
   } catch(Exception ex) { if(!qa) MessageBox.Show(ex.Message,"ArchaeoHub Setup",MessageBoxButtons.OK,MessageBoxIcon.Error); return 1; }
 }
}