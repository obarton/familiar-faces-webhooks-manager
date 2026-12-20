from django.contrib import admin

from .models import VoucherCode, VoucherGrant, VoucherRule


@admin.register(VoucherRule)
class VoucherRuleAdmin(admin.ModelAdmin):
    list_display = ['name', 'ticket_value', 'is_active', 'amount_per_trip', 'starts_at',
                    'ends_at', 'uber_program_id', 'last_synced_at']
    list_filter = ['is_active', 'voucher_type']
    search_fields = ['name', 'ticket_value', 'uber_program_id']
    readonly_fields = ['id', 'uber_program_id', 'uber_dirty', 'codes_requested',
                       'last_synced_at', 'last_error', 'created_at', 'updated_at']


@admin.register(VoucherCode)
class VoucherCodeAdmin(admin.ModelAdmin):
    list_display = ['code_text', 'rule', 'claimed', 'created_at']
    list_filter = ['claimed', 'rule']
    search_fields = ['code_text', 'code_id']
    readonly_fields = ['id', 'created_at', 'updated_at']


@admin.register(VoucherGrant)
class VoucherGrantAdmin(admin.ModelAdmin):
    list_display = ['email', 'rule', 'status', 'attempts', 'sent_at', 'created_at']
    list_filter = ['status', 'rule']
    search_fields = ['email']
    raw_id_fields = ['webhook_event', 'code']
    readonly_fields = ['id', 'created_at', 'updated_at']
