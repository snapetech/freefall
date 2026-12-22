# A Windows Forms window with four buttons that each open another window: one
# that leaves the keyboard where it is, a message box, Save As and a second
# form. It prints what the keys did, and where.
# "Mine" is open from the start: the person's own window of the same program.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
# Add-Type warns on standard output that Quiet adds nothing public.
Add-Type -WarningAction SilentlyContinue -ReferencedAssemblies System.Windows.Forms -TypeDefinition @'
public class Quiet : System.Windows.Forms.Form {
    protected override bool ShowWithoutActivation { get { return true; } }
}
'@
function Write-Out($text) { [Console]::Out.WriteLine($text); [Console]::Out.Flush() }
function New-Form($title, $x, $y) {
    $form = New-Object Windows.Forms.Form -Property @{ Text = $title; StartPosition = 'Manual' }
    $form.SetBounds($x, $y, 360, 220)
    $form
}
function Add-Box($form, $x = 10) {
    $box = New-Object Windows.Forms.TextBox
    $box.SetBounds($x, 10, 180, 26)
    $box.Add_TextChanged({ Write-Out "$($this.FindForm().Text) $($this.Text)" })
    $form.Controls.Add($box)
    $form.Tag = $box
}
$task = New-Form 'Task' 620 120
$task.Height = 250
Add-Box $task 150
$mine = New-Form 'Mine' 620 400
Add-Box $mine
$open = @{
    Quiet = {
        [void] $task.Tag.Focus()
        $quiet = New-Object Quiet -Property @{ Text = 'Quiet'; StartPosition = 'Manual' }
        $quiet.SetBounds(200, 120, 360, 220)
        Add-Box $quiet
        $quiet.Show()
    }
    Box  = { Write-Out "Box $([Windows.Forms.MessageBox]::Show('Sure?', 'Box', 'OKCancel'))" }
    Save = { Write-Out "Save $((New-Object Windows.Forms.SaveFileDialog).ShowDialog())" }
    New  = { $new = New-Form 'New' 200 400; Add-Box $new; $new.Show() }
}
$y = 10
foreach ($name in 'Quiet', 'Box', 'Save', 'New') {
    $button = New-Object Windows.Forms.Button -Property @{ Text = $name }
    $button.SetBounds(10, $y, 120, 30)
    # Later, so the press itself is over when the window opens.
    $button.Add_Click({ [void] $task.BeginInvoke([Action] $open[$this.Text]) })
    $task.Controls.Add($button)
    $y += 45
}
$task.Add_Shown({ $mine.Show(); $task.Activate(); Write-Out "ready pid=$PID" })
[void] $task.ShowDialog()
