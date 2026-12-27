using System;
using System.Diagnostics;
using System.IO;
using System.Text.RegularExpressions;

internal static class LarkShim
{
    /// <summary>将原始命令行参数直接交给桌面程序，等待其退出并返回退出码。</summary>
    private static int Main()
    {
        string target = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "lark.path");
        // 仅去掉程序名，保留参数原有的引号、空格和换行。
        string arguments = Regex.Replace(Environment.CommandLine, @"^(?:""[^""]*""|\S+)\s*", "");
        try
        {
            var start = new ProcessStartInfo(File.ReadAllText(target), arguments) { UseShellExecute = false };
            using (Process cli = Process.Start(start))
            {
                cli.WaitForExit();
                return cli.ExitCode;
            }
        }
        catch (Exception error)
        {
            Console.Error.WriteLine("lark: " + error.Message);
            return 1;
        }
    }
}
