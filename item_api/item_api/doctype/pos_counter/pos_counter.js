frappe.ui.form.on("POS Counter", {
	refresh(frm) {
		if (frm.is_new() || !frm.doc.enabled) return;

		const label = frm.doc.api_key ? __("Regenerate API Keys") : __("Generate API Keys");
		frm.add_custom_button(label, () => {
			if (!frm.doc.api_key) return generate(frm);
			frappe.confirm(
				__("The current key and secret will stop working. Continue?"),
				() => generate(frm)
			);
		}).addClass("btn-primary");
	},
});

function generate(frm) {
	frm.call({ doc: frm.doc, method: "generate_keys", freeze: true }).then(({ message }) => {
		if (!message) return;
		const field = (label, value) => ({
			fieldtype: "Data",
			fieldname: frappe.scrub(label),
			label,
			default: value,
			read_only: 1,
		});
		const dialog = new frappe.ui.Dialog({
			title: __("API keys for counter {0}", [frm.doc.name]),
			fields: [
				{
					fieldtype: "HTML",
					options: `<p class="text-danger">${__("Copy the secret now. It is not shown again.")}</p>`,
				},
				field("API Key", message.api_key),
				field("API Secret", message.api_secret),
			],
			primary_action_label: __("Copy both"),
			primary_action() {
				frappe.utils.copy_to_clipboard(
					`API Key: ${message.api_key}\nAPI Secret: ${message.api_secret}`
				);
			},
		});
		dialog.show();
		frm.reload_doc();
	});
}
