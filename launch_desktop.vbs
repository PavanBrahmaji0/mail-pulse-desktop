Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
appDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = appDir
pythonw = appDir & "\.venv\Scripts\pythonw.exe"
pythonExe = appDir & "\.venv\Scripts\python.exe"
script = appDir & "\desktop_app.py"

If fso.FileExists(pythonw) Then
    shell.Run """" & pythonw & """ """ & script & """", 0, False
Else
    shell.Run """" & pythonExe & """ """ & script & """", 0, False
End If
