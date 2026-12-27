Set fso = CreateObject("Scripting.FileSystemObject")
Set WshShell = CreateObject("WScript.Shell")
scriptsDir = fso.GetParentFolderName(WScript.ScriptFullName)
rootDir = fso.GetParentFolderName(scriptsDir)
venvPyw = rootDir & "\.venv\Scripts\pythonw.exe"
If fso.FileExists(venvPyw) Then
    pywBin = venvPyw
Else
    pywBin = "pythonw.exe"
End If
WshShell.CurrentDirectory = rootDir
WshShell.Run """" & pywBin & """ -m chirp tray", 0, False
