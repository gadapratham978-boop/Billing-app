' Starts run_server.bat with no window (used by auto-start).
Set sh = CreateObject("WScript.Shell")
here = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\"))
mode = "online"
If WScript.Arguments.Count > 0 Then mode = WScript.Arguments(0)
sh.Run "cmd /c """"" & here & "run_server.bat"" " & mode & """", 0, False
