# Switch Inventory for SharePoint

The Switch Inventory web part displays saved Aruba AOS-CX and Legacy HP switch reports with the device name, management IP, model, and collection time. Select a port to see the link state, mode, VLAN, and redacted interface configuration available in its report.

## Standalone SharePoint HTML page

If the site's **Site Pages** library offers **Create or upload → Upload HTML page**, you can publish a self-contained snapshot. Generate it from the repository root:

```powershell
python server/export_switch_view.py --database data/nexora.db --output data/runs/switch-inventory.html
```

Upload the file to **Site Pages**, verify the port map, and publish the page for the intended network operations readers. Add a Quick Link on the NAM Infrastructure Operations page to the published HTML page. **Location** filters the switch list and the HTTPS Wi-Fi controller links. **All locations** shows all listed controllers. Switches without a location appear under **No location assigned**. The HTML includes its saved reports and runs without data requests. [Microsoft’s HTML page instructions](https://support.microsoft.com/en-us/sharepoint/create-edit-publish-html-pages)

To include Wi-Fi controller links, put the local `switch-controllers.local.json` beside the database. Use a JSON array of objects with `site` and `ips` fields. The `ips` field contains IPv4 address strings. The exporter includes those addresses only in the generated HTML.

### Schedule the HTML export on Windows

1. On the computer running NEXORA, run `(Get-Command python).Source` in PowerShell to find the Python executable.
2. In Windows Task Scheduler, choose **Create Task**. Set a daily trigger with a one-hour repeat interval and an indefinite duration.
3. Add a **Start a program** action with the Python executable as **Program/script**, `server\export_switch_view.py --database data\nexora.db --output data\runs\switch-inventory.html` as **Add arguments**, and `C:\Users\xpi\nexora` as **Start in**. Use the active company database path if it differs.
4. Run the task once and check its result. The task leaves the destination file untouched when the snapshot and template are unchanged. Schedule report collection separately if you need fresh switch readings.

The scheduled task generates the HTML. To publish a refreshed report manually, upload it to **Site Pages** and publish it using the site's page workflow.

### Test the publishing flow

1. Choose a SharePoint document library restricted to the network operations team and synchronize it to the NEXORA computer. Set the scheduled export's output to `switch-inventory.html` in that synced folder once the path is confirmed.
2. In Power Automate, create an automated cloud flow using the SharePoint **When a file is created or modified (properties only)** trigger. Point it at the staging library and folder, and add a condition for the filename `switch-inventory.html`.
3. Add **Get file content** with the trigger's file identifier. Add **Get file metadata using path** for a test copy of the existing HTML page in **Site Pages**. Then add **Update file** using the test page's identifier from the metadata step and the content from the staging file.
4. Verify that the test page still opens as HTML and shows the updated location filter and port settings. If the update leaves a draft, follow the site's publishing and approval setup. Confirm that a reader can see the updated version before changing the flow to target the production page.

Microsoft documents the flow's file operations and the HTML page publishing process separately. Verify that the combination works in the target site before relying on automatic publishing. [SharePoint connector documentation](https://learn.microsoft.com/en-us/connectors/sharepointonline/) · [HTML page publishing guidance](https://support.microsoft.com/en-us/sharepoint/create-edit-publish-html-pages)

## Build

From this directory, run `npm ci` and `npm run build` with Node.js 26 LTS. The package is written to `sharepoint/solution/sharepoint-switch-view.sppkg`.

## Deploy to NAM Infrastructure Operations

1. Deploy the package through the App Catalog and add the app to the NAM Infrastructure Operations site. [Microsoft’s web part deployment guide](https://learn.microsoft.com/en-us/sharepoint/dev/spfx/web-parts/get-started/serve-your-web-part-in-a-sharepoint-page)
2. Export a snapshot from the NEXORA company database. From the repository root, run:

   ```powershell
   python server/export_switch_view.py --database data/nexora.db --output "$env:TEMP/switch-inventory.json"
   ```

   Use the active company database path if it differs. The exporter opens the database read-only and uses the latest saved report for each switch’s current IP.
3. Upload or sync the snapshot to a document library in the same site. Grant access to the network operations readers and review the snapshot before the initial upload. The web part reads the file under the viewer’s existing SharePoint permissions.
4. Edit the NAM Infrastructure Operations page, add **Switch Inventory**, and set the file path relative to the site, for example `Shared Documents/switch-inventory.json`. Publish the page.
5. To refresh the view, export and replace the same file after NEXORA collects updated reports. A SharePoint-synced folder can serve as the output destination for an existing approved job. The web part reads the latest published file on page load.
