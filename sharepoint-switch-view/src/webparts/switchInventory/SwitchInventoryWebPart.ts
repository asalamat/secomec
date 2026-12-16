import { type IPropertyPaneConfiguration, PropertyPaneTextField } from '@microsoft/sp-property-pane';
import { BaseClientSideWebPart } from '@microsoft/sp-webpart-base';

import styles from './SwitchInventoryWebPart.module.scss';

const labels = { up: 'Up', down: 'No link', disabled: 'Disabled', unknown: 'Status unknown' };

interface Port {
  name: string;
  state: keyof typeof labels;
  mode: string;
  vlan: string;
  configuration: string;
}

interface Switch {
  name: string;
  ip: string;
  model: string;
  collectedAt?: number;
  ports: Port[];
}

interface Snapshot {
  version: number;
  switches: Switch[];
}

function element<K extends keyof HTMLElementTagNameMap>(tag: K, text = '', className = ''): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function showSwitch(device: Switch, panel: HTMLElement): void {
  const heading = element('h3', device.name);
  const identity = element('p', [device.ip, device.model || 'Model unavailable'].join(' · '), styles.muted);
  const timestamp = typeof device.collectedAt === 'number' ?
    'Report collected ' + new Date(device.collectedAt * 1000).toLocaleString() : 'Collection time unavailable';
  panel.replaceChildren(heading, identity, element('p', timestamp, styles.muted));

  if (!device.ports.length) {
    panel.append(element('p', 'This report did not contain physical ports.'));
    return;
  }

  const ports = element('div', '', styles.ports);
  ports.setAttribute('role', 'group');
  ports.setAttribute('aria-label', 'Switch ports');
  const details = element('section', 'Select a port to view its saved configuration.', styles.details);
  details.setAttribute('aria-live', 'polite');
  let selected: HTMLButtonElement | undefined;

  for (const port of device.ports) {
    const label = labels[port.state] || labels.unknown;
    const button = element('button', '', styles.port);
    button.type = 'button';
    button.dataset.state = port.state;
    button.setAttribute('aria-pressed', 'false');
    button.append(element('strong', port.name, styles.mono), element('small', label));
    button.addEventListener('click', () => {
      selected?.setAttribute('aria-pressed', 'false');
      selected = button;
      button.setAttribute('aria-pressed', 'true');
      const settings = [label, port.mode, port.vlan ? 'VLAN ' + port.vlan : 'VLAN unavailable'];
      const configuration = port.configuration ?
        element('pre', port.configuration, styles.configuration) :
        element('p', 'This report did not include a configuration for this port.');
      if (configuration instanceof HTMLPreElement) configuration.tabIndex = 0;
      details.replaceChildren(element('h4', 'Port ' + port.name), element('p', settings.filter(Boolean).join(' · ')), configuration);
    });
    ports.append(button);
  }

  panel.append(element('h4', 'Port map'), ports, details);
}

export default class SwitchInventoryWebPart extends BaseClientSideWebPart<{ snapshotPath: string }> {
  private renderId = 0;

  public render(): void {
    const renderId = ++this.renderId;
    const view = element('section', '', styles.switchInventory);
    const status = element('p', 'Loading switch inventory…');
    status.setAttribute('role', 'status');
    view.append(element('h2', 'Switch inventory'), status);
    this.domElement.replaceChildren(view);
    this.loadSnapshot().then(snapshot => {
      if (renderId !== this.renderId) return;
      if (!snapshot.switches.length) {
        status.textContent = 'No saved switch reports are available.';
        return;
      }
      const label = element('label', 'Switch', styles.switchLabel);
      const picker = element('select');
      snapshot.switches.forEach((device, index) => {
        const option = element('option', device.name === device.ip ? device.name : device.name + ' · ' + device.ip);
        option.value = String(index);
        picker.append(option);
      });
      label.append(picker);
      const panel = element('section');
      picker.addEventListener('change', () => showSwitch(snapshot.switches[picker.selectedIndex], panel));
      showSwitch(snapshot.switches[0], panel);
      status.replaceWith(label, panel);
    }).catch((error: Error) => {
      if (renderId === this.renderId) status.textContent = error.message;
    });
  }

  protected onDispose(): void {
    ++this.renderId;
    this.domElement.replaceChildren();
  }

  private async loadSnapshot(): Promise<Snapshot> {
    const path = (this.properties.snapshotPath || '').trim();
    if (!/\.json$/i.test(path) || /[\\?#:]/.test(path) ||
        path.split('/').some(part => !part || part === '.' || part === '..')) {
      throw new Error('Set the inventory file path relative to this SharePoint site in the web part settings.');
    }
    const web = this.context.pageContext.web;
    const file = web.serverRelativeUrl.replace(/\/$/, '') + '/' + path;
    const url = new URL(web.absoluteUrl.replace(/\/$/, '') + '/_api/web/GetFileByServerRelativePath(decodedUrl=@path)/$value');
    url.searchParams.set('@path', "'" + file.replace(/'/g, "''") + "'");
    const response = await fetch(url.href, { credentials: 'same-origin', cache: 'no-store' }).catch(() => {
      throw new Error('SharePoint could not load the inventory file. Reload the page to try again.');
    });
    if (response.status === 403 || response.status === 401) {
      throw new Error('You need read access to the switch inventory file.');
    }
    if (response.status === 404) throw new Error('The switch inventory file was not found. Check the web part settings.');
    if (!response.ok) throw new Error('SharePoint could not load the inventory file. Reload the page to try again.');
    const snapshot = await response.json().catch(() => undefined) as Snapshot | undefined;
    if (snapshot?.version !== 1 || !Array.isArray(snapshot.switches)) {
      throw new Error('The switch inventory file is not a supported NEXORA export.');
    }
    return snapshot;
  }

  protected getPropertyPaneConfiguration(): IPropertyPaneConfiguration {
    return {
      pages: [{
        groups: [{
          groupName: 'Inventory source',
          groupFields: [PropertyPaneTextField('snapshotPath', {
            label: 'Inventory file path relative to this site',
            description: 'Example: Shared Documents/switch-inventory.json'
          })]
        }]
      }]
    };
  }
}
