-- Install DownloadPulse: the DMG's installer, beside DownloadPulse.app and the
-- Applications link (packaging/desktop/macos/build-app.sh compiles it with
-- osacompile, puts install.sh in its Resources and signs it as it signs the
-- application; dmg-settings.py places it). Dragging DownloadPulse onto
-- Applications still installs it; this also updates one that is running, as
-- the Windows installer does (packaging/desktop/windows/installer.nsi,
-- TakeDataRootLock and CloseRunningDownloadPulse), in the same words:
--   * DownloadPulse running from Applications: asked first (Cancel / Close and
--     Install); it is closed through its own Quit -- SIGTERM, which the
--     supervisor handles as the tray's Quit (desktop/supervisor.py Signals):
--     the window, then the backend's own shutdown, which stops aria2 -- and
--     waited for (60 seconds, as on Windows). One that does not close is the
--     person's to Quit: Retry waits again, Cancel starts it again, unchanged;
--   * the DMG's DownloadPulse.app replaces Applications' with ditto (its
--     signature, extended attributes and quarantine kept as they are), with
--     the standard administrator prompt when Applications or the installed
--     copy is not the person's to change;
--   * the new DownloadPulse is opened. A cancel or a failure changes nothing,
--     and a DownloadPulse this closed is started again.
-- English only, as the Windows installer is (MUI_LANGUAGE "English" only).
--
-- DOWNLOADPULSE_INSTALLER_TEST_APPLICATIONS (an environment variable, which
-- nothing that opens it from Finder sets) names another folder in place of
-- /Applications: the test mode, run from a shell on the applet's executable.

property dialogTitle : "Install DownloadPulse"

on run
	set tool to quoted form of (POSIX path of (path to resource "install.sh"))
	set here to POSIX path of (path to me)
	set source to (do shell script "/bin/sh " & tool & " source " & quoted form of here)
	if source is "" then
		display dialog "Open the DownloadPulse disk image and run Install DownloadPulse from it." buttons {"OK"} default button "OK" with title dialogTitle with icon stop
		return
	end if
	set applicationsFolder to "/Applications"
	set testFolder to system attribute "DOWNLOADPULSE_INSTALLER_TEST_APPLICATIONS"
	if testFolder is not "" then set applicationsFolder to testFolder
	set target to applicationsFolder & "/DownloadPulse.app"
	set closed to false
	if (do shell script "/bin/sh " & tool & " running " & quoted form of target) is "yes" then
		-- Cancel (error -128) ends the run here: nothing has been changed.
		display dialog "DownloadPulse is running. Setup will close it, update it and start it again." & return & return & "Downloads in progress continue where they left off." buttons {"Cancel", "Close and Install"} default button "Close and Install" cancel button "Cancel" with title dialogTitle with icon note
		repeat
			set closed to true
			if (do shell script "/bin/sh " & tool & " close " & quoted form of target) is "closed" then exit repeat
			try
				display dialog "DownloadPulse did not close. Quit it from its menu-bar menu (Quit), then choose Retry." & return & return & "Cancel: quit setup (nothing has been changed)" buttons {"Cancel", "Retry"} default button "Retry" cancel button "Cancel" with title dialogTitle with icon caution
			on error number -128
				reopen(tool, target)
				return
			end try
		end repeat
	end if
	try
		if (do shell script "/bin/sh " & tool & " writable " & quoted form of target) is "yes" then
			do shell script "/bin/sh " & tool & " install " & quoted form of source & " " & quoted form of target
		else
			do shell script "/bin/sh " & tool & " install " & quoted form of source & " " & quoted form of target with prompt "Install DownloadPulse wants to replace DownloadPulse in " & applicationsFolder & "." with administrator privileges
		end if
	on error errorText number errorNumber
		if closed then reopen(tool, target)
		if errorNumber is -128 then return
		display dialog "DownloadPulse could not be installed in " & applicationsFolder & ". Nothing was changed." & return & return & errorText buttons {"OK"} default button "OK" with title dialogTitle with icon stop
		return
	end try
	reopen(tool, target)
end run

on reopen(tool, target)
	do shell script "/bin/sh " & tool & " open " & quoted form of target
end reopen
