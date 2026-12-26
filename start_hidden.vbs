' Launch bionic_rpc.py without a console window (Windows).
' Tip: put a shortcut to this file in shell:startup to run at login.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = scriptDir
sh.Run "pythonw.exe """ & scriptDir & "\bionic_rpc.py""", 0, False
